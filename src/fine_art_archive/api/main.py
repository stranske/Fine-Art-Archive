"""FastAPI app — browse + rate the Fine Art Archive.

Rating writes go to `data/ratings_log.jsonl` (append-only). The JSONL
schema matches `preference_model_design.md`'s event-log spec, so the
Parquet rollup later can read these straight in.
"""

from __future__ import annotations

import functools
import hashlib
import io
import json
import logging
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

from fine_art_archive.preference.bradley_terry import fit, next_pair, recommended_comparisons

from . import gates, store
from .config import (
    DEFAULT_ART_WORKS_ROOT,
    LEGACY_CHECKOUT_PREFERENCE_COMPARISONS,
    LEGACY_CHECKOUT_RATINGS_LOG,
    REPO_ROOT,
    env_path,
    preference_comparisons_path,
)

logger = logging.getLogger(__name__)

_ui_file_override = os.environ.get("FAA_UI_FILE")
UI_FILE = (
    Path(_ui_file_override).resolve()
    if _ui_file_override
    else REPO_ROOT / "src" / "fine_art_archive" / "ui" / "index.html"
)
HTMX_VERSION = "1.9.10"
HTMX_FILE = REPO_ROOT / "src" / "fine_art_archive" / "ui" / "vendor" / "htmx.min.js"
# The detector that fills the upgrade CSV is a workspace script, not a repo one
# (`Claude Project/scripts/detect_variant_upgrades.py`). Defaulting these to
# REPO_ROOT with no override meant the producer wrote one file and the app read
# another, so the review screen showed "no candidates" — indistinguishable from
# a detector that had found nothing. Every other external path here already
# takes a FAA_* override; these two were the outliers.
VARIANT_UPGRADE_DECISIONS = env_path(
    "FAA_VARIANT_UPGRADE_DECISIONS", REPO_ROOT / "data" / "variant_upgrade_decisions.jsonl"
)
VARIANT_UPGRADE_CSV = env_path(
    "FAA_VARIANT_UPGRADE_CSV", REPO_ROOT / "variant_upgrade_candidates.csv"
)
PREFERENCE_COMPARISONS = preference_comparisons_path()
LEGACY_PREFERENCE_COMPARISONS = LEGACY_CHECKOUT_PREFERENCE_COMPARISONS
LEGACY_RATINGS_LOG = LEGACY_CHECKOUT_RATINGS_LOG

# Canonical archive root where promoted masters live: Art/works/<wid>/master.<ext>
ART_WORKS_ROOT = env_path("FAA_ART_WORKS_ROOT", DEFAULT_ART_WORKS_ROOT)
IMAGE_CACHE_DIR = env_path("FAA_IMAGE_CACHE_DIR", REPO_ROOT / "data" / "image_cache")
# DeepZoom tiles are proxied from the source pyramid and cached here on first
# view. Kept OFF the (Dropbox-synced) archive by default — hundreds of thousands
# of tiny tile files must not hit cloud-sync. Override with FAA_TILES_CACHE_DIR.
TILES_CACHE_DIR = env_path("FAA_TILES_CACHE_DIR", Path.home() / ".faa-tiles")

# A fresh checkout ships exactly this many fixture sidecars and no manifest.csv.
# That, and only that, is the "manifest not configured yet" state /healthz is
# allowed to call healthy. Defined once and consumed by both the endpoint and
# the test that pins the allowance, so the two cannot drift apart.
FRESH_CHECKOUT_SIDECAR_WORKS = 1

# What clears manifest drift. Reported alongside the drift itself so the number
# arrives with its remedy: the 2026-08-05 gap went unnoticed for a month partly
# because nothing anywhere named a producer for the file, and a reader had no
# way to tell "behind" from "unfixable".
#
# Built from THIS process's interpreter and THIS checkout's path, never a bare
# "python3 scripts/...". More than one checkout of this repo exists on a given
# machine, each with its own manifest.csv beside it, and the app is routinely
# served from a different one than the operator has open. A relative command
# would be copy-pasted into whichever directory the shell happened to be in and
# would rebuild a manifest the running app never reads -- reporting success
# while the drift it was meant to clear stayed exactly where it was.
MANIFEST_REBUILD_COMMAND = f"{sys.executable} {REPO_ROOT / 'scripts' / 'build_manifest.py'}"
#: The mechanism that clears a stale variant-upgrade row. Named here so the
#: gate can print it: a gate that cannot say what would clear it is already
#: defective, and this one had no stated drain at all.
#:
#: The detector is NOT a script in this repo -- it lives in the operator's
#: workspace beside the staging tree it scans. Printing a bare
#: a bare repo-relative path to it named a drain that does not exist here, so
#: an operator following the gate's own advice from a checkout
#: got "No such file": the same defect as the executor this endpoint used to
#: name, and the same relative-path trap MANIFEST_REBUILD_COMMAND above exists
#: to avoid. Absolute by default, overridable for a workspace laid out
#: differently.
#: Quoted, because the workspace directory is literally named "Claude Project".
#: An absolute path that a shell splits on its own space is no more runnable
#: than the relative one it replaced — the same defect twice, the second time
#: with a path that is correct and still fails on paste.
VARIANT_DETECT_COMMAND = os.environ.get("FAA_VARIANT_DETECT_COMMAND") or (
    "python3 "
    + shlex.quote(
        str(
            DEFAULT_ART_WORKS_ROOT.parent.parent
            / "Claude Project"
            / "scripts"
            / "detect_variant_upgrades.py"
        )
    )
)

app = FastAPI(
    title="Fine Art Archive — Companion API",
    description="Browse + rate the canonical Fine Art Archive.",
    version="0.2.0",
    # FastAPI 0.165+ enables OTEL request logging by default; the bundled call shape
    # disagrees with opentelemetry-api 1.46's get_logger() and breaks TestClient.
    telemetry={"logs": False},
)


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, BaseException):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(_json_safe(exc.errors()))},
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _bad_work_id(exc: ValueError) -> HTTPException:
    return HTTPException(400, str(exc))


def _get_work_checked(work_id: str) -> dict | None:
    try:
        return store.get_work(work_id)
    except ValueError as exc:
        raise _bad_work_id(exc) from exc


def _sidecar_path_checked(work_id: str) -> Path:
    try:
        return store.sidecar_path(work_id)
    except ValueError as exc:
        raise _bad_work_id(exc) from exc


def _archive_work_dir_checked(work_id: str) -> Path:
    try:
        return store.contained_work_path(ART_WORKS_ROOT, work_id)
    except ValueError as exc:
        raise _bad_work_id(exc) from exc


def _contained_master_filename(work_dir: Path, filename: str) -> Path:
    work_root = work_dir.resolve(strict=False)
    candidate = (work_root / filename).resolve(strict=False)
    if not candidate.is_relative_to(work_root):
        raise HTTPException(400, "master filename escapes work directory")
    return candidate


def _manifest_placeholder_work(work_id: str) -> dict | None:
    row = store.get_manifest_row(work_id)
    if row is None:
        return None
    return {
        "work_id": work_id,
        "title": row.get("title", ""),
        "artist": {
            "name": row.get("artist_name", ""),
            "wikidata_q": row.get("artist_wikidata_q", ""),
        },
        "year": row.get("year", ""),
        "medium": row.get("medium", ""),
        "files": {"variants": []},
        "_sidecar_status": "missing",
        "_sidecar_message": "Metadata is not staged yet for this work.",
    }


# --------------------------------------------------------------------------
# Browse endpoints (unchanged)
# --------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def root() -> FileResponse:
    if not UI_FILE.exists():
        raise HTTPException(404, "UI not found")
    # Tell the browser never to cache index.html so UI edits show up on a
    # plain reload (no Cmd+Shift+R needed). The JS/CSS are inline in the
    # file so there are no separate cached assets to worry about.
    return FileResponse(
        UI_FILE,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get(f"/ui/vendor/htmx-{HTMX_VERSION}.min.js")
def htmx_vendor() -> FileResponse:
    if not HTMX_FILE.exists():
        raise HTTPException(404, "htmx asset not found")
    return FileResponse(
        HTMX_FILE,
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


#: Quarantine directories name their own expiry: `<date>__<reason>__purge-after-<date>`
#: (D02). Nothing ever read that date. On 2026-09-02 eight directories were past
#: it, the oldest by 78 days, holding ~1.8 GB — a deletion deadline encoded in a
#: filename that no code parses is a gate whose drain does not exist. Reporting
#: it is the durable fix; purging stays a human decision.
_PURGE_AFTER_RE = re.compile(r"purge-after-(\d{4}-\d{2}-\d{2})")


def _quarantine_report(root: Path, today: date | None = None) -> dict | None:
    """Overdue and TTL-less quarantine directories under `root`.

    None means the directory could not be read — distinct from "nothing is
    overdue", which is `{"overdue": [], ...}`. A quarantine tree that cannot be
    listed must not report clean.

    `no_ttl` is tracked beside `overdue` because a quarantine with no
    `purge-after-` date in its name can never come due at all: it is the same
    defect one step earlier, and it is the quieter of the two.
    """
    today = today or date.today()
    try:
        entries = [child for child in root.iterdir() if child.is_dir()]
    except OSError:
        return None
    overdue: list[dict] = []
    no_ttl: list[str] = []
    for child in entries:
        match = _PURGE_AFTER_RE.search(child.name)
        if match is None:
            no_ttl.append(child.name)
            continue
        try:
            due = date.fromisoformat(match.group(1))
        except ValueError:
            no_ttl.append(child.name)
            continue
        if due < today:
            overdue.append({"name": child.name, "days_overdue": (today - due).days})
    overdue.sort(key=lambda row: -row["days_overdue"])
    return {"overdue": overdue, "no_ttl": sorted(no_ttl), "total": len(entries)}


def _work_dir_ids(root: Path) -> list[str] | None:
    """Sorted work directory IDs, or None when the tree cannot be read."""
    try:
        return sorted(child.name for child in root.iterdir() if child.is_dir())
    except OSError:
        return None


def _count_work_dirs(root: Path) -> int | None:
    """Count directories without turning an unreadable tree into an empty one."""
    ids = _work_dir_ids(root)
    return None if ids is None else len(ids)


def _count_nonempty_lines(path: Path) -> int | None:
    """Count non-blank lines in a UTF-8 history file, or None if unreadable."""
    try:
        with path.open(encoding="utf-8") as handle:
            return sum(1 for line in handle if line.strip())
    except (OSError, UnicodeError):
        return None


def _competing_history_conflict(
    *,
    name: str,
    active_path: Path,
    legacy_path: Path,
    env_var: str,
) -> dict[str, Any] | None:
    """Surface a competing checkout history file without dropping or double-counting records.

    The resolved active path (explicit env override > FAA_WORKSPACE > DEFAULT_WORKSPACE)
    always wins as the single read/write source. When a legacy checkout file also exists
    at a distinct path, it is neither merged into reads (avoiding double-counting) nor
    deleted or rewritten (preserving every record on disk), and the conflict is surfaced.
    """
    if not legacy_path.is_file():
        return None
    if legacy_path.resolve(strict=False) == active_path.resolve(strict=False):
        return None
    active_exists = active_path.is_file()
    active_records = _count_nonempty_lines(active_path) if active_exists else 0
    competing_records = _count_nonempty_lines(legacy_path)
    return {
        "name": name,
        "kind": ("coexisting_checkout_history" if active_exists else "unmigrated_checkout_history"),
        "winner": "active",
        "active_path": str(active_path),
        "active_exists": active_exists,
        "active_records": active_records,
        "competing_path": str(legacy_path),
        "competing_exists": True,
        "competing_records": competing_records,
        "env_var": env_var,
        "message": (
            f"Competing checkout {name} history at {legacy_path} "
            f"({competing_records} record(s)) is not being read or modified; "
            f"active history at {active_path} wins. Reconcile manually or set "
            f"{env_var} explicitly."
        ),
    }


def _preference_comparisons_conflict() -> dict[str, Any] | None:
    return _competing_history_conflict(
        name="preference_comparisons",
        active_path=PREFERENCE_COMPARISONS,
        legacy_path=LEGACY_PREFERENCE_COMPARISONS,
        env_var="FAA_PREFERENCE_COMPARISONS",
    )


def _ratings_log_conflict() -> dict[str, Any] | None:
    return _competing_history_conflict(
        name="ratings_log",
        active_path=store.RATINGS_LOG,
        legacy_path=LEGACY_RATINGS_LOG,
        env_var="FAA_RATINGS_LOG",
    )


def _history_sources() -> list[dict[str, Any]]:
    """Active rating and preference-comparison history files and whether they exist."""
    ratings_path = store.RATINGS_LOG
    comparisons_path = PREFERENCE_COMPARISONS
    return [
        {
            "name": "ratings_log",
            "path": str(ratings_path),
            "exists": ratings_path.is_file(),
            "env_var": "FAA_RATINGS_LOG",
            "records": _count_nonempty_lines(ratings_path),
            "conflict": _ratings_log_conflict(),
        },
        {
            "name": "preference_comparisons",
            "path": str(comparisons_path),
            "exists": comparisons_path.is_file(),
            "env_var": "FAA_PREFERENCE_COMPARISONS",
            "records": _count_nonempty_lines(comparisons_path),
            "conflict": _preference_comparisons_conflict(),
        },
    ]


@app.get("/healthz")
def healthz() -> dict:
    corrupt_line_count = store.ratings_corrupt_line_count()
    queues_invalid_count = _queue_invalid_count()
    manifest = store.load_manifest()
    manifest_loaded = len(manifest)
    sidecar_ids = _work_dir_ids(store.WORKS)
    sidecar_works = None if sidecar_ids is None else len(sidecar_ids)
    manifest_ids = {row["work_id"] for row in manifest if row.get("work_id")}
    manifest_missing = None if sidecar_ids is None else sorted(set(sidecar_ids) - manifest_ids)
    manifest_extra = None if sidecar_ids is None else sorted(manifest_ids - set(sidecar_ids))
    archive_works = _count_work_dirs(ART_WORKS_ROOT)

    # The manifest is the operator UI's ONLY navigation path, and until
    # 2026-09-01 nothing regenerated it on promotion. On 2026-08-05 that left 18
    # promoted works servable but unfindable — browse showed 3393 against 3411
    # on disk — while this endpoint reported ok:true throughout, because `ok`
    # only ever looked at ratings and queues. A work the operator cannot find
    # cannot be rated, so it never enters the curation loop. Drift is therefore
    # a health fact. `scripts/build_manifest.py` is now the producer that
    # clears it; `manifest_remedy` below names it in the response, because a
    # gate that cannot say what would clear it is defective however accurate
    # its number is.
    manifest_drift = None if sidecar_works is None else manifest_loaded - sidecar_works
    # An ABSENT or empty manifest is "not configured" ONLY when there is
    # nothing to navigate: a fresh checkout ships one fixture sidecar and no
    # manifest at all, and failing health there would be a false alarm on every
    # dev machine. An empty manifest over a POPULATED tree is the opposite —
    # it is total navigation loss, every work on disk unfindable, which is
    # strictly worse than the partial drift this endpoint already fires on.
    # Until 2026-08-25 the `manifest_loaded == 0` arm short-circuited without
    # consulting `sidecar_works`, computed four lines above, so `ok` was
    # non-monotonic in the severity of the very condition it exists to detect:
    # 0 rows over 3411 sidecars reported healthy while 1 row over 3411 did not.
    # Nothing in this repository wrote manifest.csv until 2026-09-01, so that
    # was the default state of every fresh deployment against a real works tree
    # — and on this machine it had reached all 3499 works, the file never
    # having existed.
    nothing_to_navigate = sidecar_works is None or sidecar_works <= FRESH_CHECKOUT_SIDECAR_WORKS
    # Equal counts can hide a replaced/renamed work. Compare actual navigation
    # IDs as well; preserve the fresh-checkout exception and numeric drift.
    membership_matches = manifest_missing == [] and manifest_extra == []
    drift_is_healthy = (manifest_loaded == 0 and nothing_to_navigate) or (
        manifest_drift == 0 and membership_matches
    )
    # The owner's decision record, REPORTED but deliberately not part of `ok`.
    #
    # Both loaders return an empty set for a file they cannot open, so "you have
    # decided nothing" and "I am looking in the wrong place" are the same value,
    # and something has to tell them apart. But absence is genuinely ambiguous:
    # a fresh checkout has decided nothing and its files correctly do not exist.
    # Gating `ok` on it fired on every dev machine and in CI -- the same false
    # alarm the manifest arm above documents and avoids -- so the signal is
    # published here with the remedy, and the loud warning lives on the Review
    # page, where absence actually misleads and where the wording can be true
    # in both cases: if you have made decisions, they are not being read.
    decisions = gates.decisions_sources()
    decisions_missing = [d["name"] for d in decisions if not d["exists"] or d["records"] is None]
    history_sources = _history_sources()
    history_conflicts = [h["conflict"] for h in history_sources if h["conflict"] is not None]
    return {
        "ok": (corrupt_line_count == 0 and queues_invalid_count == 0 and drift_is_healthy),
        "decisions_sources": decisions,
        "decisions_missing": decisions_missing,
        "decisions_remedy": (
            None
            if not decisions_missing
            else "verify FAA_ARTIST_ALLOWLIST / FAA_WORK_DECISIONS, then recover the "
            "expected decision files before relying on filtered review counts"
        ),
        "history_sources": history_sources,
        "history_conflicts": history_conflicts,
        "ratings_log_path": str(store.RATINGS_LOG),
        "ratings_log_exists": store.RATINGS_LOG.is_file(),
        "preference_comparisons_path": str(PREFERENCE_COMPARISONS),
        "preference_comparisons_exists": PREFERENCE_COMPARISONS.is_file(),
        "manifest_loaded": manifest_loaded,
        "manifest_remedy": None if drift_is_healthy else MANIFEST_REBUILD_COMMAND,
        "sidecar_works": sidecar_works,
        "archive_works": archive_works,
        "manifest_drift": manifest_drift,
        # Bound response size while retaining the full mismatch cardinalities.
        "manifest_missing": None if manifest_missing is None else manifest_missing[:50],
        "manifest_extra": None if manifest_extra is None else manifest_extra[:50],
        "manifest_missing_count": None if manifest_missing is None else len(manifest_missing),
        "manifest_extra_count": None if manifest_extra is None else len(manifest_extra),
        # FYI only — deliberately NOT part of `ok`. An expired quarantine is not
        # an outage and must never block; it is a fact that had no reader.
        "quarantine": _quarantine_report(ART_WORKS_ROOT.parent / "quarantine"),
        "ratings_count": store.count_ratings(),
        "ratings_corrupt_line_count": corrupt_line_count,
        "queues_invalid_count": queues_invalid_count,
    }


@app.get("/works")
def list_works(
    q: str | None = None,
    artist: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict:
    return store.list_works(q=q, artist=artist, limit=limit, offset=offset)


@app.get("/works/{work_id}")
def get_work(work_id: str) -> dict:
    w = _get_work_checked(work_id)
    if w is None:
        placeholder = _manifest_placeholder_work(work_id)
        if placeholder is None:
            raise HTTPException(404, f"no sidecar for {work_id}")
        w = placeholder
    # Attach the latest rating for this work, if any
    latest = store.latest_rating(work_id)
    if latest is not None:
        w = {**w, "_latest_rating": latest}
    # Whether the archived file actually opens. Three acquired masters are
    # truncated, and without this the rating view asks for a judgement on a
    # picture it is showing as a broken-image icon.
    w = {**w, "_file_health": store.master_health(work_id)}
    return w


@app.get("/artists")
def list_artists(limit: int = Query(100, ge=1, le=2000)) -> list[dict]:
    return store.list_artists(limit=limit)


@app.get("/dossiers")
def list_dossiers() -> dict:
    """work_ids that have a populated dossier — lets the library grid mark them."""
    ids = sorted(store.work_ids_with_dossier())
    return {"total": len(ids), "work_ids": ids}


# --------------------------------------------------------------------------
# E-paper output: playlist → render → SD card
#
# The survey (docs/EINK_DEVICE_SURVEY.md) found three unrelated ways to get an
# image onto a >15in panel and no single one safe to bet on, so the pipeline is
# device-agnostic in the middle: select works, render to a panel's palette, then
# hand the result to whichever transport the device offers. SD/USB is
# implemented first because it is the only ingest path every open device shares,
# needs no network, and keeps working after a vendor folds.
#
# Dithering happens HERE rather than on the device. It is the largest single
# determinant of how a reproduction looks and every vendor except BLOOMIN8 does
# it internally with an undocumented pipeline.
# --------------------------------------------------------------------------
from fine_art_archive import eink as _eink  # noqa: E402
from fine_art_archive import sidecar  # noqa: E402

# Writing to a removable volume from an HTTP endpoint deserves a boundary even
# in a single-user local app: a typo'd path should not be able to scribble into
# the archive or a system directory. Exports must land under one of these roots.
EINK_EXPORT_ROOTS = [
    Path(p).expanduser().resolve(strict=False)
    for p in os.environ.get(
        "FAA_EINK_EXPORT_ROOTS",
        os.pathsep.join(
            ["/Volumes", str(Path.home() / "Desktop"), str(Path.home() / "eink-cards")]
        ),
    ).split(os.pathsep)
    if p.strip()
]


def _checked_export_dir(raw: str) -> Path:
    if not raw or not raw.strip():
        raise HTTPException(400, "export path required")
    cand = Path(raw).expanduser().resolve(strict=False)
    for root in EINK_EXPORT_ROOTS:
        if cand == root or root in cand.parents:
            return cand
    raise HTTPException(
        400,
        f"export path must be under one of {[str(r) for r in EINK_EXPORT_ROOTS]} "
        f"(set FAA_EINK_EXPORT_ROOTS to change). Got: {cand}",
    )


def _eink_master(work_id: str) -> Path | None:
    try:
        work_dir = _archive_work_dir_checked(work_id)
    except HTTPException:
        return None
    if not work_dir.is_dir():
        return None
    resolved_work_dir = work_dir.resolve(strict=False)

    def contained_master(candidate: Path) -> Path | None:
        """Return only masters whose resolved target remains in this work's directory."""
        resolved_candidate = candidate.resolve(strict=False)
        if not resolved_candidate.is_relative_to(resolved_work_dir):
            return None
        return resolved_candidate

    for ext in ("jpeg", "jpg", "png", "tif", "tiff", "webp"):
        cand = work_dir / f"master.{ext}"
        if cand.exists():
            contained = contained_master(cand)
            if contained is not None:
                return contained
    found = sorted(work_dir.glob("master.*"))
    for candidate in found:
        if not sidecar.is_master_image(candidate.name):
            continue
        contained = contained_master(candidate)
        if contained is not None:
            return contained
    return None


def _all_sidecars() -> list[tuple[str, dict]]:
    global _sidecars_cache
    signature = store._dossier_signature()
    if _sidecars_cache is not None and _sidecars_cache[0] == signature:
        return _sidecars_cache[1]
    out: list[tuple[str, dict]] = []
    root = store.WORKS
    if not root.is_dir():
        _sidecars_cache = (signature, out)
        return out
    for d in sorted(root.iterdir()):
        p = d / "meta.json"
        if not p.is_file():
            continue
        try:
            out.append((d.name, json.loads(p.read_text())))
        except (OSError, ValueError):
            continue
    _sidecars_cache = (signature, out)
    return out


_sidecars_cache: tuple[object, list[tuple[str, dict]]] | None = None
_ratings_cache: tuple[tuple[int, int] | None, dict[str, dict[str, int]]] | None = None


def _cached_ratings() -> dict[str, dict[str, int]]:
    global _ratings_cache
    try:
        st = store.RATINGS_LOG.stat()
        signature: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        signature = None
    if _ratings_cache is None or _ratings_cache[0] != signature:
        _ratings_cache = (signature, _eink.load_ratings(store.RATINGS_LOG))
    return _ratings_cache[1]


def _request_supplies(body: BaseModel, field: str) -> bool:
    """Work with either supported Pydantic field-set spelling."""
    fields_set = getattr(body, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(body, "__fields_set__", set())
    return fields_set is not None and field in fields_set


_VISUAL_DESCRIPTOR_VERSION = "rgb-16x16-bilinear-v1"
_VISUAL_DESCRIPTOR_CACHE_MAX_ENTRIES = 256
_visual_descriptor_cache: dict[tuple[object, ...], tuple[float, ...]] = {}
_visual_descriptor_cache_lock = threading.Lock()


def _visual_descriptor_key(master: Path, observed: os.stat_result) -> tuple[object, ...]:
    return (
        str(master.resolve(strict=True)),
        observed.st_dev,
        observed.st_ino,
        observed.st_mtime_ns,
        observed.st_ctime_ns,
        observed.st_size,
        observed.st_mode,
        _VISUAL_DESCRIPTOR_VERSION,
    )


def _compute_visual_descriptor(source: BinaryIO) -> tuple[float, ...]:
    """Decode descriptor pixels separately from response image rendering."""
    from PIL import Image

    with Image.open(source) as image:
        thumbnail = image.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
        return tuple(channel / 255.0 for channel in thumbnail.tobytes())


def _local_visual_embedding(work_id: str) -> list[float]:
    """Return a deterministic, local pixel descriptor for one archive master.

    This is deliberately not a network model call.  The diversity selector only
    needs a stable representation whose distances reflect image content; a small
    RGB thumbnail does that while keeping preview requests bounded and making the
    evidence source explicit: the locally stored archive master.
    """
    master = _eink_master(work_id)
    if master is None:
        raise ValueError(
            f"local master image evidence is missing for {work_id}; "
            "cannot derive a preference-diverse embedding"
        )
    try:
        # Open even on cache hits: revoked access and missing masters must keep
        # failing live. Identity comes from this open file, not an earlier stat.
        with master.open("rb") as source:
            key = _visual_descriptor_key(master, os.fstat(source.fileno()))
            with _visual_descriptor_cache_lock:
                cached = _visual_descriptor_cache.pop(key, None)
                if cached is not None:
                    _visual_descriptor_cache[key] = cached
                    return list(cached)
            vector = _compute_visual_descriptor(source)
            # Do not retain a descriptor if the file changed during decoding.
            if key == _visual_descriptor_key(master, os.fstat(source.fileno())):
                with _visual_descriptor_cache_lock:
                    _visual_descriptor_cache[key] = vector
                    while len(_visual_descriptor_cache) > _VISUAL_DESCRIPTOR_CACHE_MAX_ENTRIES:
                        del _visual_descriptor_cache[next(iter(_visual_descriptor_cache))]
            return list(vector)
    except OSError as exc:
        raise ValueError(
            f"local master image evidence for {work_id} cannot be read; "
            "cannot derive a preference-diverse embedding"
        ) from exc


def _derived_preference_evidence(
    work_ids: list[str],
    ratings: dict[str, dict[str, int]],
    *,
    include_quality: bool = True,
    include_embeddings: bool = True,
) -> tuple[dict[str, float], dict[str, list[float]]]:
    """Derive the server-owned evidence required by preference-diverse mode."""
    quality_scores = (
        {
            work_id: float(ratings[work_id]["quality"])
            for work_id in work_ids
            if "quality" in ratings.get(work_id, {})
        }
        if include_quality
        else {}
    )
    embeddings = (
        {work_id: _local_visual_embedding(work_id) for work_id in work_ids}
        if include_embeddings
        else {}
    )
    return quality_scores, embeddings


class PlaylistIn(BaseModel):
    """Inline selection preview with preview-only caller quality_scores/embeddings.

    ``target`` names a registered destination panel. Preview resolves that key
    before selection and reports it. Per-item strategy and gamut evidence stay
    master-derived Spectra-6 policy and do not change with the panel.

    Caller evidence applies to this request only; it is not saved or reused by
    later previews. Saved/served and exported selections use server-owned
    evidence, so matching their selection is not guaranteed.
    """

    spec: dict = Field(
        default_factory=dict,
        description="Selection spec. Caller quality_scores/embeddings apply only to this "
        "preview in preference-diverse mode; ordered mode ignores them. Supply evidence "
        "as top-level request fields; putting either mapping inside spec returns HTTP 400. Saved/served "
        "and exported selections use server-owned evidence, so matching their "
        "selection is not guaranteed.",
    )
    quality_scores: dict[str, float] = Field(
        default_factory=dict,
        description="Preview-only quality evidence for preference-diverse selection. "
        "Omission derives server-owned ratings independently of embeddings. An explicit "
        "empty mapping is invalid and returns HTTP 400; ordered mode ignores this mapping. "
        "Saved/served and exported selections use server-owned evidence, so matching "
        "their selection is not guaranteed.",
    )
    embeddings: dict[str, list[float]] = Field(
        default_factory=dict,
        description="Preview-only embeddings for preference-diverse selection. "
        "Omission derives server-owned local-master descriptors independently of quality_scores. "
        "An explicit empty mapping is invalid and returns HTTP 400; ordered mode ignores "
        "this mapping. Saved/served and exported selections use server-owned "
        "evidence, so matching their selection is not guaranteed.",
    )
    target: str = Field(
        default="gooddisplay-315-diy",
        description=(
            "Destination panel key from the render-target registry. Resolved "
            "before selection; an unknown key is HTTP 400, including when "
            "sample is 0. Omitted, it resolves to gooddisplay-315-diy. "
            "Selection and per-item strategy/gamut evidence do not depend on "
            "it: that evidence is master-derived Spectra-6 policy and is "
            "target-independent."
        ),
    )
    sample: int = Field(default=24, ge=0, le=200)


def _build_eink_playlist(
    sidecars: list[tuple[str, dict]],
    spec: _eink.PlaylistSpec,
    *,
    ratings: dict[str, dict[str, int]],
    quality_scores: dict[str, float] | None = None,
    embeddings: dict[str, list[float]] | None = None,
) -> _eink.PlaylistResult:
    """Resolve one selection with the same filtered evidence for every delivery path.

    None derives server-owned evidence. An explicitly supplied empty mapping
    remains empty, so preview cannot silently replace invalid caller evidence.
    """
    dossier_ids = set(store.work_ids_with_dossier())
    needs_quality = quality_scores is None
    needs_embeddings = embeddings is None
    if spec.selection_mode == "preference-diverse" and (needs_quality or needs_embeddings):
        candidates = _eink.build(
            sidecars,
            _eink.PlaylistSpec.from_dict(
                {**spec.__dict__, "selection_mode": "ordered", "limit": None}
            ),
            ratings=ratings,
            dossier_ids=dossier_ids,
        )
        derived_quality, derived_embeddings = _derived_preference_evidence(
            candidates.work_ids,
            ratings,
            include_quality=needs_quality,
            include_embeddings=needs_embeddings,
        )
        if needs_quality:
            quality_scores = derived_quality
        if needs_embeddings:
            embeddings = derived_embeddings
    return _eink.build(
        sidecars,
        spec,
        ratings=ratings,
        dossier_ids=dossier_ids,
        quality_scores=quality_scores,
        embeddings=embeddings,
    )


class ExportIn(BaseModel):
    """Export an inline or saved spec using current server-owned selection evidence.

    Caller quality_scores/embeddings are preview-only inputs to PlaylistIn.
    They are not export inputs; matching an overridden preview's selection is not guaranteed.
    Undeclared quality_scores/embeddings fields are ignored, including empty mappings.
    """

    playlist_id: str | None = Field(
        default=None,
        description="Saved playlist to export. When supplied, its stored spec, target, "
        "dither and fit override the corresponding request fields. Selection uses "
        "current server-owned evidence, not preview-only caller quality_scores/embeddings; "
        "matching an overridden preview's selection is not guaranteed.",
    )
    spec: dict = Field(
        default_factory=dict,
        description="Inline selection spec, ignored when playlist_id is supplied. "
        "Preference-diverse selection derives quality scores from current server-owned "
        "ratings and embeddings from local masters. Caller quality_scores/embeddings "
        "are preview-only and are ignored as top-level export fields, including empty mappings. "
        "Putting either mapping inside spec returns HTTP 400; "
        "matching an overridden preview's selection is not guaranteed.",
    )
    target: str = "gooddisplay-315-diy"
    path: str
    dither: str = "floyd-steinberg"
    fit: str | None = None
    # Constrained, not free-form: an unvalidated string let `?fmt=jpeg`
    # through and produced a card whose dither had been destroyed.
    fmt: Literal["png", "bmp"] = "png"
    write: bool = False
    overwrite: bool = False


@app.get("/eink/targets")
def eink_targets() -> dict:
    return {
        "targets": [t.as_dict() for t in _eink.TARGETS.values()],
        "export_roots": [str(r) for r in EINK_EXPORT_ROOTS],
        "intervals": sorted(_eink.INTERVALS),
        "palette_warning": "All palettes are ESTIMATES. No vendor publishes a colour profile "
        "at these sizes, so on-panel colour will differ until a real panel "
        "is measured.",
    }


@app.get("/eink/facets")
def eink_facets() -> dict:
    """Every filterable value that exists in the archive RIGHT NOW.

    Derived, not declared. A hardcoded control list stops matching the archive
    the moment tagging improves — genre coverage went 3% to 65% in one pass and
    brought `theme:` and `era-depicted:` with it, so any fixed set of dropdowns
    would have been wrong within a day. The UI renders its controls from this,
    which is what makes the filter surface expand with the data.
    """
    sidecars = _all_sidecars()
    facets = _eink.discover_facets(sidecars)
    # Mood counts still need a pass through the matcher, since a mood is a query
    # rather than a value that can be counted off a tag index.
    res = _eink.build(sidecars, _eink.PlaylistSpec(sort="as-filtered"))
    facets["mood_counts"] = dict(res.facets["mood"])
    return facets


@app.post("/eink/playlist/preview")
def eink_playlist_preview(body: PlaylistIn) -> dict:
    """Select a playlist and report master-derived Spectra-6 evidence.

    ``body.target`` is resolved through the render-target registry before
    selection. An unknown key returns HTTP 400 even when ``sample`` is 0, so
    an empty item list is not a silent acceptance of a bad panel. The response
    keeps the existing selection fields and adds the resolved target key,
    evidence calibration ``Spectra-6``, and evidence scope ``master-derived
    and target-independent``. Per-item strategy and gamut evidence are still
    taken from ``render_evidence`` on the master and do not vary by panel.

    In preference-diverse mode, optional preview-only caller quality_scores and
    embeddings work as follows: each omitted evidence mapping is derived from
    server-owned ratings or local masters; explicit mappings, including empty
    ones, are used as supplied. Caller evidence applies to this request only;
    later previews without mappings derive server-owned evidence again.
    Caller evidence is not persisted. Saved/served playlists and exports use current
    server-owned evidence through
    _build_eink_playlist, so matching their selection is not guaranteed.
    Ordered mode ignores caller quality_scores/embeddings.
    """
    try:
        tgt = _eink.get_target(body.target)
    except KeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        spec = _eink.PlaylistSpec.from_dict(body.spec)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    sidecars = _all_sidecars()
    ratings = _eink.load_ratings(store.RATINGS_LOG)
    try:
        res = _build_eink_playlist(
            sidecars,
            spec,
            ratings=ratings,
            quality_scores=(
                body.quality_scores if _request_supplies(body, "quality_scores") else None
            ),
            embeddings=body.embeddings if _request_supplies(body, "embeddings") else None,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc

    by_id = dict(sidecars)
    from fine_art_archive.eink.playlist import _artist_of, parse_year, source_year

    items = []
    for wid in res.work_ids[: body.sample]:
        sc = by_id.get(wid) or {}
        item = {
            "work_id": wid,
            "title": sc.get("title") or "",
            "artist": _artist_of(sc),
            "year": parse_year(source_year(sc)),
            "has_master": _eink_master(wid) is not None,
        }
        master = _eink_master(wid)
        if master is not None:
            from PIL import Image

            with Image.open(master) as im:
                evidence = _eink.render_evidence(im)
            item["render_strategy"] = evidence.strategy
            item["render_strategy_reason"] = evidence.reason
            item["gamut_verdict"] = evidence.gamut_verdict
        items.append(item)
    # `selected` stays the full selection, including works with no master.
    # `items` is only the sample, so a master count taken from those rows
    # under-counts once `sample` truncates. This total covers every selected id.
    available_for_delivery = sum(_eink_master(wid) is not None for wid in res.work_ids)
    return {
        "total_candidates": res.total_candidates,
        "matched": res.matched,
        "selected": len(res.work_ids),
        "available_for_delivery": available_for_delivery,
        "coverage": res.coverage,
        "facets": {k: [list(t) for t in v] for k, v in res.facets.items()},
        "selection_diagnostics": res.selection_diagnostics,
        "items": items,
        "work_ids": res.work_ids,
        "target": tgt.key,
        "evidence_calibration": "Spectra-6",
        "evidence_scope": "master-derived and target-independent",
    }


@app.get("/works/{work_id}/eink_preview")
def eink_preview(
    work_id: str,
    target: str = "gooddisplay-315-diy",
    dither: str = "floyd-steinberg",
    fit: str | None = None,
    max_px: int = Query(900, ge=120, le=2400),
) -> Response:
    """A rendered preview of what the panel would actually show.

    Rendered at reduced size for speed, but through the SAME pipeline as the
    card — fit, range compression, then dither — so the preview shows the real
    posterisation and dither texture rather than a smooth approximation.
    """
    master = _eink_master(work_id)
    if master is None:
        raise HTTPException(404, f"no local master for {work_id}")
    try:
        tgt = _eink.get_target(target)
        render_fit = _eink.coerce_fit(fit)
        if dither not in ("none", "floyd-steinberg", "atkinson"):
            raise ValueError(f"unsupported dither method {dither!r}")
    except KeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    # Local import to match the surrounding style (the resize endpoint below
    # does the same) and to keep module import cheap. Not a guard against a
    # missing dependency: pillow and numpy are both REQUIRED in pyproject.toml,
    # so `fine_art_archive.eink` above can import them at module scope safely.
    from PIL import Image

    scale = min(1.0, max_px / max(tgt.width, tgt.height))
    small = _eink.RenderTarget(
        key=tgt.key,
        label=tgt.label,
        width=max(8, int(tgt.width * scale)),
        height=max(8, int(tgt.height * scale)),
        palette_name=tgt.palette_name,
        fit=tgt.fit,
        rotate=tgt.rotate,
    )
    try:
        with Image.open(master) as im:
            evidence = _eink.render_evidence(im)
            im.draft("RGB", (small.width * 2, small.height * 2))
            out = _eink.render_for_target(
                im, small, fit=render_fit, method=dither, strategy=evidence.strategy
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"render failed: {exc}") from exc

    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return Response(
        buf.getvalue(),
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "X-Palette-Measured": str(tgt.palette.measured),
            "X-Render-Strategy": evidence.strategy,
        },
    )


@app.post("/eink/playlist/export")
def eink_playlist_export(body: ExportIn) -> dict:
    """Export an inline spec or saved playlist using current server-owned evidence.

    Both forms derive preference-diverse quality scores from ratings and
    embeddings from local masters through _build_eink_playlist, as saved/served
    resolution does. Caller quality_scores/embeddings are preview-only and do
    not apply here; matching an overridden preview's selection is not guaranteed.
    Undeclared quality_scores/embeddings fields are ignored, including empty mappings.
    Selection is resolved live, so later changes to the archive, ratings or masters
    can change membership even when the preview did not supply caller evidence.
    A saved playlist_id supplies its stored spec and rendering settings.
    """
    dest = _checked_export_dir(body.path)
    body_spec, target, dither, fit = body.spec, body.target, body.dither, body.fit
    if body.playlist_id:
        pl = _get_playlist_or_404(body.playlist_id)
        body_spec, target, dither = pl.spec, pl.target, pl.dither
        fit = pl.fit
    try:
        spec = _eink.PlaylistSpec.from_dict(body_spec)
        tgt = _eink.get_target(target)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc

    sidecars = _all_sidecars()
    try:
        res = _build_eink_playlist(
            sidecars,
            spec,
            ratings=_cached_ratings(),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc

    by_id = dict(sidecars)
    from fine_art_archive.eink.playlist import _artist_of, parse_year, source_year

    items = [
        _eink.ExportItem(
            work_id=wid,
            title=(by_id.get(wid) or {}).get("title") or "",
            artist=_artist_of(by_id.get(wid) or {}),
            year=parse_year(source_year(by_id.get(wid) or {})),
        )
        for wid in res.work_ids
    ]
    try:
        rep = _eink.export(
            items,
            dest,
            tgt,
            master_for=_eink_master,
            fmt=body.fmt,
            method=dither,
            fit=fit,
            overwrite=body.overwrite,
            dry_run=not body.write,
            spec=spec.__dict__,
        )
    except FileExistsError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    out = rep.as_dict()
    render_evidence = rep.render_evidence
    if rep.dry_run:
        # A plan may report proposed evidence; writes report only successfully
        # delivered items from the writer's actual policy, without reopening.
        from PIL import Image

        for wid in res.work_ids:
            master = _eink_master(wid)
            if master is None:
                continue
            with Image.open(master) as im:
                evidence = _eink.render_evidence(im)
            render_evidence.append(
                {
                    "work_id": wid,
                    "render_strategy": evidence.strategy,
                    "render_strategy_reason": evidence.reason,
                    "gamut_verdict": evidence.gamut_verdict,
                }
            )
    out.update(
        {
            "path": str(dest),
            "target": tgt.key,
            "selected": len(items),
            "palette_measured": tgt.palette.measured,
            "render_evidence": render_evidence,
        }
    )
    return out


# --------------------------------------------------------------------------
# Dossier page + research depth
# --------------------------------------------------------------------------
DOSSIER_UI_FILE = REPO_ROOT / "src" / "fine_art_archive" / "ui" / "dossier.html"
RESEARCH_REQUESTS = env_path(
    "FAA_RESEARCH_REQUESTS", REPO_ROOT / "data" / "research_requests.jsonl"
)
# A request is a standing hint, not an obligation: anything older than this is
# treated as expired so an un-actioned backlog cannot accumulate.
RESEARCH_REQUEST_TTL_DAYS = 30
# Section weights for the depth score — what a reader actually gets, not raw
# source count. A dossier heavy on provenance but empty on close-looking is
# shallow for our purposes however many footnotes it carries.
_DEPTH_SECTIONS = {"reading": 22, "stories": 22, "composition": 18, "context": 8, "provenance": 6}


@app.get("/works/{work_id}/dossier")
def dossier_page(work_id: str) -> FileResponse:
    """Standalone dossier page, linked from the work detail.

    Kept off the rating view deliberately: the dossier is long-form reading and
    competes with rating for attention when inlined.
    """
    _get_work_checked(work_id)  # 400 on a malformed id before we serve anything
    if not DOSSIER_UI_FILE.exists():
        raise HTTPException(404, "dossier UI not found")
    return FileResponse(
        DOSSIER_UI_FILE,
        media_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


def _depth_report(dossier: dict | None) -> dict:
    """Score how well-developed a dossier is, and say what is missing.

    Exists so a viewer can judge whether commissioning deeper research looks
    promising *before* paying for it — an empty `reading` section plus a stack
    of unread promising leads is a much better bet than a dossier that has
    already mined everything available.
    """
    if not dossier:
        return {
            "score": 0,
            "n_sources": 0,
            "n_high_authority": 0,
            "n_promising_unread": 0,
            "kinds_covered": [],
            "gaps": ["no dossier yet"],
            "sections": {},
            "last_developed_at": None,
            "design_version": None,
        }
    refs = dossier.get("references") or []
    research = dossier.get("research") or {}
    pool = research.get("source_pool") or []
    kinds = sorted({str(r.get("kind")) for r in refs if r.get("kind")})
    high = sum(1 for r in refs if (r.get("authority_score") or 0) >= 8)
    promising = sum(
        1 for s in pool if str(s.get("status", "")).lower() in {"promising", "paywalled", "unread"}
    )

    score = 0.0
    sections, gaps = {}, []
    for name, weight in _DEPTH_SECTIONS.items():
        n = len(dossier.get(name) or [])
        sections[name] = n
        # Saturating: the first few items carry most of the value.
        score += weight * min(n, 5) / 5
        if n == 0:
            gaps.append(f"no {name}")
    score += 12 * min(len(refs), 8) / 8  # breadth of citation
    score += 12 * min(len(kinds), 5) / 5  # variety of source type
    if not high:
        gaps.append("no high-authority source")
    if len(kinds) <= 2:
        gaps.append("narrow source mix")
    return {
        "score": round(min(score, 100.0), 1),
        "n_sources": len(refs),
        "n_high_authority": high,
        "n_promising_unread": promising,
        "kinds_covered": kinds,
        "gaps": gaps,
        "sections": sections,
        "last_developed_at": research.get("last_developed_at"),
        "design_version": research.get("design_version"),
    }


@app.get("/works/{work_id}/research")
def work_research(work_id: str) -> dict:
    """Depth report for a work. Deliberately does NOT return `source_pool`:
    the leads are the raw material for a deeper pass, not viewer-facing."""
    w = _get_work_checked(work_id)
    if w is None:
        raise HTTPException(404, f"no sidecar for {work_id}")
    report = _depth_report(w.get("dossier"))
    report["work_id"] = work_id
    report["requested"] = _open_research_request(work_id) is not None
    return report


def _research_request_storage_error(exc: OSError) -> HTTPException:
    """Retryable failure when the request log cannot be read or rewritten."""
    return HTTPException(
        503,
        {
            "error": "research_request_storage",
            "message": exc.strerror or exc.__class__.__name__,
        },
    )


def _open_research_request(work_id: str) -> dict | None:
    """Most recent non-expired request for this work, if any."""
    cutoff = datetime.now(UTC).timestamp() - RESEARCH_REQUEST_TTL_DAYS * 86400
    with _sidecar_file_lock(RESEARCH_REQUESTS):
        try:
            records = _active_research_requests(cutoff)
        except OSError as exc:
            raise _research_request_storage_error(exc) from exc
    return next((rec for rec in reversed(records) if rec.get("work_id") == work_id), None)


def _active_research_requests(cutoff: float) -> list[dict]:
    """Read valid, unexpired request records while the caller holds the lock.

    A missing log is empty. Any other read OSError propagates so writers cannot
    compact/replace a log they failed to load.
    """
    try:
        text = RESEARCH_REQUESTS.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    active: list[dict] = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
            if not isinstance(rec, dict):
                continue
            ts = datetime.fromisoformat(str(rec.get("ts"))).timestamp()
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if ts >= cutoff:
            active.append(rec)
    return active


def _replace_research_requests(records: list[dict]) -> None:
    """Atomically compact the request log; caller must hold its file lock."""
    payload = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records)
    tmp = RESEARCH_REQUESTS.with_suffix(f"{RESEARCH_REQUESTS.suffix}.{os.getpid()}.tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(RESEARCH_REQUESTS)


class ResearchRequestIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)
    focus: str | None = Field(default=None, max_length=100)


@app.post("/works/{work_id}/research_request")
def request_research(work_id: str, body: ResearchRequestIn) -> dict:
    """Record that a viewer wants this work researched further.

    Advisory and bounded. A maintainer runs the deepening pass with whatever
    model they have connected; expired requests are compacted on each write so
    an unattended queue cannot grow without limit.
    """
    w = _get_work_checked(work_id)
    if w is None:
        raise HTTPException(404, f"no sidecar for {work_id}")
    report = _depth_report(w.get("dossier"))
    rec = {
        "ts": datetime.now(UTC).isoformat(),
        "work_id": work_id,
        "title": w.get("title"),
        "note": body.note,
        "focus": body.focus,
        "depth_at_request": report["score"],
        "promising_unread": report["n_promising_unread"],
    }
    with _sidecar_file_lock(RESEARCH_REQUESTS):
        try:
            active = _active_research_requests(
                datetime.now(UTC).timestamp() - RESEARCH_REQUEST_TTL_DAYS * 86400
            )
            active.append(rec)
            _replace_research_requests(active)
        except OSError as exc:
            raise _research_request_storage_error(exc) from exc
    return {"ok": True, "expires_days": RESEARCH_REQUEST_TTL_DAYS, "request": rec}


# --------------------------------------------------------------------------
# Named queues — ordered lists of work_ids the user can load into the
# rating UI to walk a curated set (e.g. the subject-tagger v1 sample).
# Queues live as JSON files under data/queues/<name>.json with shape:
#   {"name": str, "description": str, "work_ids": [...]}
# --------------------------------------------------------------------------
QUEUES_DIR = REPO_ROOT / "data" / "queues"
_queue_invalid_count_cache: tuple[tuple[tuple[str, int, int], ...], int] | None = None


def _safe_queue_file_message(exc: OSError | UnicodeDecodeError) -> str:
    if isinstance(exc, UnicodeDecodeError):
        return str(exc)
    return exc.strerror or exc.__class__.__name__


def _queue_error_detail(
    path: Path, message: str, *, error: str = "invalid_queue_json"
) -> dict[str, object]:
    return {
        "error": error,
        "file": path.name,
        "message": message,
    }


def _queue_error(path: Path, message: str, *, error: str = "invalid_queue_json") -> HTTPException:
    return HTTPException(422, _queue_error_detail(path, message, error=error))


def _load_queue_file(path: Path) -> dict:
    try:
        queue = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        detail = _queue_error_detail(path, exc.msg)
        detail.update({"line": exc.lineno, "column": exc.colno})
        raise HTTPException(422, detail) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise _queue_error(path, _safe_queue_file_message(exc), error="invalid_queue_file") from exc
    if not isinstance(queue, dict):
        raise _queue_error(
            path, "queue file must contain a JSON object", error="invalid_queue_shape"
        )
    return queue


def _queue_files_with_signature() -> tuple[list[Path], tuple[tuple[str, int, int], ...]]:
    if not QUEUES_DIR.exists():
        return [], ()
    paths = sorted(QUEUES_DIR.glob("*.json"))
    signature: list[tuple[str, int, int]] = []
    for path in paths:
        try:
            stat_result = path.stat()
        except OSError:
            signature.append((str(path), -1, -1))
            continue
        signature.append((str(path), stat_result.st_mtime_ns, stat_result.st_size))
    return paths, tuple(signature)


def _queue_invalid_count() -> int:
    global _queue_invalid_count_cache
    paths, signature = _queue_files_with_signature()
    if not signature:
        _queue_invalid_count_cache = (signature, 0)
        return 0
    if _queue_invalid_count_cache is not None and _queue_invalid_count_cache[0] == signature:
        return _queue_invalid_count_cache[1]
    invalid = 0
    for path in paths:
        try:
            _load_queue_file(path)
        except HTTPException:
            invalid += 1
    _queue_invalid_count_cache = (signature, invalid)
    return invalid


#: Queues that are COMPUTED, not stored. A frozen list of work ids would be
#: correct for exactly as long as it took the growth tick to acquire the next
#: work -- and a rating queue that silently stops including new arrivals is
#: the same failure as a review surface that silently omits works: it reads as
#: "you have seen everything".
DYNAMIC_QUEUES = {
    "autonomous-acquisitions": (
        "Everything the growth automation acquired on its own",
        "unrated first, then newest — rate them here",
    ),
    "data-concerns": (
        "Works flagged with data concerns",
        "wrong artist, title, date, or file — clear by saving without the concern chip",
    ),
}


def _chip_label(chip_id: str) -> str:
    return _CHIP_LABELS.get(chip_id, chip_id)


def _load_queue_work(work_id: str) -> tuple[dict[str, Any] | None, bool]:
    """Load a work sidecar for queue projection without crashing on bad files.

    Returns ``(sidecar, unreadable)``. A missing sidecar returns ``(None, False)``;
    read/parse/shape errors and malformed work IDs return ``(None, True)``.
    """
    try:
        work = store.get_work(work_id)
    except (OSError, ValueError) as exc:
        logger.warning("Skipping unreadable sidecar for %r in queue: %s", work_id, exc)
        return None, True
    if work is None:
        return None, False
    if not isinstance(work, dict):
        logger.warning("Skipping non-object sidecar for %r in queue", work_id)
        return None, True
    return work, False


def _dynamic_queue(name: str) -> dict | None:
    if name not in DYNAMIC_QUEUES:
        return None
    label, description = DYNAMIC_QUEUES[name]
    if name == "data-concerns":
        concerns = store.open_data_concerns()
        if concerns is None:
            return {
                "name": label,
                "description": description,
                "available": False,
                "unavailable_reason": "ratings log could not be read",
                "work_ids": [],
                "reasons_by_work": {},
            }
        work_ids: list[str] = []
        reasons_by_work: dict[str, list[str]] = {}
        unreadable_sidecars = 0
        for wid, chips in concerns.items():
            work, unreadable = _load_queue_work(wid)
            if unreadable:
                unreadable_sidecars += 1
                continue
            if work is None:
                continue
            work_ids.append(wid)
            reasons_by_work[wid] = [_chip_label(chip) for chip in chips]
        note = (
            f"{unreadable_sidecars} flagged sidecar"
            f"{'' if unreadable_sidecars == 1 else 's'} could not be read"
            if unreadable_sidecars
            else None
        )
        return {
            "name": label,
            "description": description,
            "available": True,
            "note": note,
            "work_ids": work_ids,
            "reasons_by_work": reasons_by_work,
        }

    rows = store.acquisitions_since_epoch()

    # Unrated first: the whole point is to rate these, and a work already rated
    # is the one place in the queue where there is nothing to do. Newest first
    # within each group, which is the order the acquisitions list already uses.
    def sort_key(r: dict) -> tuple:
        return (store.count_ratings_for(r["work_id"]) > 0, _neg_ts(r.get("acquired_at")))

    return {
        "name": label,
        "description": description,
        "work_ids": [r["work_id"] for r in sorted(rows, key=sort_key)],
    }


def _neg_ts(ts: object) -> str:
    """Sort newest-first inside an ascending sort, without parsing dates."""
    text = str(ts or "")
    return "".join(chr(0x10FFFD - ord(c)) if ord(c) < 0x10FFFD else c for c in text)


@app.get("/queues")
def list_queues() -> dict:
    """List named queues available for the rating UI."""
    out = []
    invalid_queues = []
    if QUEUES_DIR.exists():
        for p in sorted(QUEUES_DIR.glob("*.json")):
            try:
                q = _load_queue_file(p)
            except HTTPException as exc:
                invalid_queues.append(exc.detail)
                continue
            out.append(
                {
                    "name": q.get("name", p.stem),
                    # The addressable key. For a file queue it is the filename
                    # stem, which may differ from the display name inside it.
                    "key": p.stem,
                    "description": q.get("description", ""),
                    "n_works": len(q.get("work_ids", [])),
                }
            )
    for key in DYNAMIC_QUEUES:
        # A separate name: `q` above is the file-backed queue dict, and reusing
        # it here made this an Optional assignment to a non-Optional variable.
        dyn = _dynamic_queue(key)
        if dyn:
            available = bool(dyn.get("available", True))
            entry: dict[str, Any] = {
                "name": dyn["name"],
                "key": key,
                "description": dyn["description"],
                "n_works": len(dyn["work_ids"]) if available else None,
                "available": available,
            }
            if not available:
                entry["unavailable_reason"] = dyn.get("unavailable_reason")
            out.append(entry)
    return {
        "queues": out,
        "queues_invalid_count": len(invalid_queues),
        "invalid_queues": invalid_queues,
    }


@app.get("/queues/{name}")
def get_queue(name: str) -> dict:
    """Return a named queue and the works it contains, in order.

    The works list mirrors /works rows so the UI can render them with
    the same renderer used for the regular list (badges, etc.).
    """
    q = _dynamic_queue(name)
    if q is None:
        p = QUEUES_DIR / f"{name}.json"
        if not p.exists():
            raise HTTPException(404, f"no queue named {name!r}")
        q = _load_queue_file(p)
    if q.get("available") is False:
        raise HTTPException(
            503,
            {
                "error": "queue_unavailable",
                "key": name,
                "message": q.get("unavailable_reason") or "queue source is unavailable",
            },
        )
    wids_ordered = q.get("work_ids", [])
    reasons_by_work = q.get("reasons_by_work")
    # Fetch each work via the store. Preserve queue order.
    works_out = []
    for wid in wids_ordered:
        w_full, _unreadable = _load_queue_work(wid)
        if w_full is None:
            continue
        # Look up the inventory row for badge data (n_ratings, last quality/fit)
        # by fetching one matching work via list_works' search index. Simpler:
        # build a minimal row from the sidecar.
        latest = store.latest_rating(wid)
        raw_artist = w_full.get("artist")
        artist = raw_artist if isinstance(raw_artist, dict) else {}
        raw_files = w_full.get("files")
        files = raw_files if isinstance(raw_files, dict) else {}
        raw_variants = files.get("variants")
        variants = raw_variants if isinstance(raw_variants, list) else []
        row: dict[str, Any] = {
            "work_id": wid,
            "title": w_full.get("title", ""),
            "artist_name": artist.get("name", ""),
            "artist_wikidata_q": artist.get("wikidata_q", ""),
            "year": w_full.get("year", ""),
            "n_variants": len(variants),
            "_last_rating": (latest or {}).get("rating"),
            "_last_quality": (latest or {}).get("quality"),
            "_last_fit": (latest or {}).get("fit"),
            "_n_ratings": store.count_ratings_for(wid),
        }
        if isinstance(reasons_by_work, dict):
            row["reasons"] = list(reasons_by_work.get(wid) or [])
        works_out.append(row)
    # File-backed queues carry a stem key; dynamic ones carry their own.
    key = name
    return {
        "name": q.get("name", name),
        "key": key,
        "description": q.get("description", ""),
        "total": len(works_out),
        "works": works_out,
    }


# --------------------------------------------------------------------------
# Acquisition review — the condition attached to grant G55.
#
# G55 lets Track A promote up to 200 works/month with nobody in the loop. Tim
# approved that conditionally: he must be able to see what arrived and record
# that he has looked at it. These two endpoints are that condition.
#
# It is a VIEW, not a work queue. Growth never waits on it, nothing expires,
# and leaving it unread costs nothing — so no backlog can accumulate. That
# property is the whole reason the standing grant is safe to hold.
# --------------------------------------------------------------------------
ACQUISITION_REVIEW_EVENTS = REPO_ROOT / "data" / "acquisition_review_events.jsonl"


class AcquisitionReviewIn(BaseModel):
    reviewer: str = "tim"
    note: str = ""
    undo: bool = False


@app.get("/acquisitions")
def list_acquisitions(reviewed: str = "any", limit: int = 500) -> dict:
    """Works acquired in the autonomous era. `reviewed` = any | yes | no."""
    if reviewed not in {"any", "yes", "no"}:
        raise HTTPException(400, "reviewed must be one of: any, yes, no")
    if limit < 1:
        raise HTTPException(400, "limit must be >= 1")
    rows = store.acquisitions_since_epoch()
    n_total = len(rows)
    n_unreviewed = sum(1 for r in rows if not r["reviewed"])
    if reviewed == "yes":
        rows = [r for r in rows if r["reviewed"]]
    elif reviewed == "no":
        rows = [r for r in rows if not r["reviewed"]]
    return {
        "epoch": store.AUTOMATION_EPOCH,
        "total": n_total,
        "unreviewed": n_unreviewed,
        "returned": len(rows[:limit]),
        "works": rows[:limit],
    }


@app.post("/works/{work_id}/acquisition_review")
def acquisition_review(work_id: str, body: AcquisitionReviewIn) -> dict:
    """Mark a work reviewed (or un-mark it), recording the fact in history.

    Written as a `history` event rather than a new sidecar field: `history` is
    already required, already append-only, already the audit trail, and its
    `op` is already a free-form string — so this needs no schema change and
    inherits the durability of the record it joins.
    """
    try:
        store.validate_work_id(work_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    sc_path = _sidecar_path_checked(work_id)
    if not sc_path.exists():
        raise HTTPException(404, f"no sidecar for {work_id}")

    ts = _now()
    with _sidecar_file_lock(sc_path):
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        history = sc.setdefault("history", [])
        if body.undo:
            kept = [e for e in history if e.get("op") != store.OWNER_REVIEW_OP]
            if len(kept) == len(history):
                raise HTTPException(409, f"{work_id} was not marked reviewed")
            # `history` requires minItems 1; the acquisition event always remains,
            # so removing review events can never empty it.
            sc["history"] = kept
            action = "unreviewed"
        else:
            if any(e.get("op") == store.OWNER_REVIEW_OP for e in history):
                raise HTTPException(409, f"{work_id} is already marked reviewed")
            history.append(
                {
                    "ts": ts,
                    "actor": body.reviewer,
                    "op": store.OWNER_REVIEW_OP,
                    "notes": body.note or None,
                }
            )
            action = "reviewed"
        if not sidecar.is_valid(sc):
            raise HTTPException(500, "refusing to write a sidecar that fails validation")
        _write_sidecar_atomic(sc_path, sc)

    _append_acquisition_review_event(
        {
            "ts": ts,
            "work_id": work_id,
            "action": action,
            "reviewer": body.reviewer,
            "note": body.note or None,
        }
    )
    store.invalidate_acquisitions_cache()
    return {"work_id": work_id, "action": action, "ts": ts}


def _append_acquisition_review_event(event: dict) -> None:
    ACQUISITION_REVIEW_EVENTS.parent.mkdir(parents=True, exist_ok=True)
    with open(ACQUISITION_REVIEW_EVENTS, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------
# Pairwise preference — forced choice among tied absolute ratings (N-C7).
#
# Absolute fit scores tie at the corpus median; head-to-head picks link works
# into a comparison graph and Bradley-Terry turns that into strengths. The
# append-only JSONL is the sole store — nothing writes to sidecars or ratings.
# --------------------------------------------------------------------------


def _load_preference_comparison_pairs() -> list[tuple[str, str]]:
    conflict = _preference_comparisons_conflict()
    if conflict is not None:
        logger.warning("%s", conflict["message"])
    if not PREFERENCE_COMPARISONS.is_file():
        return []
    pairs: list[tuple[str, str]] = []
    with open(PREFERENCE_COMPARISONS, encoding="utf-8") as handle:
        for lineno, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                logger.warning(
                    "Skipping invalid preference comparison in %s:%d",
                    PREFERENCE_COMPARISONS,
                    lineno,
                )
                continue
            if not isinstance(row, dict):
                logger.warning(
                    "Skipping invalid preference comparison in %s:%d",
                    PREFERENCE_COMPARISONS,
                    lineno,
                )
                continue
            winner = row.get("winner")
            loser = row.get("loser")
            if not (isinstance(winner, str) and isinstance(loser, str) and winner and loser):
                logger.warning(
                    "Skipping invalid preference comparison in %s:%d",
                    PREFERENCE_COMPARISONS,
                    lineno,
                )
                continue
            pairs.append((winner, loser))
    return pairs


def _append_preference_comparison_event(event: dict) -> None:
    PREFERENCE_COMPARISONS.parent.mkdir(parents=True, exist_ok=True)
    with open(PREFERENCE_COMPARISONS, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def _preference_candidate_ids(work_ids: list[str]) -> list[str]:
    if not work_ids:
        raise HTTPException(400, "at least one work_id is required")
    seen: set[str] = set()
    candidates: list[str] = []
    for wid in work_ids:
        if wid in seen:
            continue
        seen.add(wid)
        try:
            if store.get_work(wid) is None:
                raise HTTPException(404, f"no sidecar for {wid}")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        candidates.append(wid)
    return candidates


def _scoped_preference_pairs(
    candidates: set[str], pairs: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    return [(w, loser) for w, loser in pairs if w in candidates and loser in candidates]


class PreferenceComparisonIn(BaseModel):
    winner: str
    loser: str


@app.get("/preference/comparisons/next")
def preference_comparisons_next(
    work_id: Annotated[list[str], Query(min_length=1)],
) -> dict:
    candidates = _preference_candidate_ids(work_id)
    candidate_set = set(candidates)
    conflict = _preference_comparisons_conflict()
    scoped = _scoped_preference_pairs(candidate_set, _load_preference_comparison_pairs())
    bt = fit(scoped)
    pair = next_pair(candidates, scoped, bt.strengths)
    return {
        "pair": list(pair) if pair else None,
        "comparisons_done": len(scoped),
        "recommended": recommended_comparisons(len(candidates)),
        "conflict": conflict,
    }


@app.post("/preference/comparisons")
def record_preference_comparison(body: PreferenceComparisonIn) -> dict:
    if body.winner == body.loser:
        raise HTTPException(400, "winner and loser must differ")
    for wid in (body.winner, body.loser):
        try:
            if store.get_work(wid) is None:
                raise HTTPException(404, f"no sidecar for {wid}")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    ts = datetime.now(UTC).isoformat()
    # Store picks as submitted; swapping winner/loser here inverts ranking (see
    # tests/test_preference_comparisons.py::test_ranking_follows_the_picks).
    event = {"ts": ts, "winner": body.winner, "loser": body.loser}
    _append_preference_comparison_event(event)
    return event


@app.get("/preference/comparisons/summary")
def preference_comparisons_summary(
    work_id: Annotated[list[str], Query(min_length=1)],
) -> dict:
    candidates = _preference_candidate_ids(work_id)
    candidate_set = set(candidates)
    conflict = _preference_comparisons_conflict()
    scoped = _scoped_preference_pairs(candidate_set, _load_preference_comparison_pairs())
    bt = fit(scoped)
    strength_by_id = dict(bt.strengths)
    for wid in candidates:
        strength_by_id.setdefault(wid, 1.0)
    ranking = [
        {"work_id": wid, "strength": strength_by_id[wid]}
        for wid in sorted(candidates, key=lambda w: -strength_by_id[w])
    ]
    compared_ids = {wid for comp in bt.components for wid in comp}
    unlinked = [wid for wid in candidates if wid not in compared_ids]
    total_components = len(bt.components) + len(unlinked)
    comparable = len(candidates) <= 1 or total_components <= 1
    notes = list(bt.notes)
    if conflict is not None:
        notes.append(conflict["message"])
    if not comparable and unlinked:
        notes.append(
            f"unlinked works have no comparisons yet ({', '.join(unlinked)}) — "
            f"the candidate set has {total_components} disconnected components "
            "and cannot be ranked on one scale yet"
        )
    return {"ranking": ranking, "comparable": comparable, "notes": notes, "conflict": conflict}


# --------------------------------------------------------------------------
# Subject-tag reviewer actions — confirm / reject / add / freetext_review.
# Mutates the sidecar's subject.content_tags (idempotent) AND appends an
# audit event to data/subject_tag_events.jsonl so we can reconstruct the
# review history later.
# --------------------------------------------------------------------------
SUBJECT_TAG_EVENTS = REPO_ROOT / "data" / "subject_tag_events.jsonl"


class SubjectActionIn(BaseModel):
    action: str  # confirm | reject | add | reset | freetext_review
    tag: str = ""
    text: str = ""
    reviewer: str = "tim"


@contextmanager
def _sidecar_file_lock(path: Path):
    lock_path = gates.resolve_automation_lock_path(
        path.with_suffix(path.suffix + ".lock"),
        gates.sidecar_lock_name(path),
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock_file:
        try:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            with suppress(NameError, OSError):
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _write_sidecar_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        if path.exists():
            tmp_path.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _append_subject_tag_event(event: dict) -> None:
    SUBJECT_TAG_EVENTS.parent.mkdir(parents=True, exist_ok=True)
    with open(SUBJECT_TAG_EVENTS, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------
# Tier-3 (CLIP) tagger, on demand for one work.
#
# The tagger is a subprocess rather than an in-process import on purpose: it
# pulls in torch + transformers and loads ~890 MB of CLIP weights, and the app
# should stay startable on a machine that has neither. If the script is absent
# the button reports that plainly instead of the endpoint 500ing.
#
# It runs with --apply, so the merge rules in merge_into_sidecar are what
# protect existing Wikidata/reviewer data -- see that function and its gate at
# Claude Project/scripts/test_vision_tag_merge.py.
# --------------------------------------------------------------------------
# The tagger implementation and policy are versioned with this API.  The
# operational corpus remains separately mounted through FAA_WORKSPACE.
DEFAULT_TAGGER_SCRIPT = REPO_ROOT / "scripts" / "vision_tag_works.py"
TAGGER_SCRIPT = env_path("FAA_TAGGER_SCRIPT", DEFAULT_TAGGER_SCRIPT)
TAGGER_PYTHON = os.environ.get("FAA_TAGGER_PYTHON") or sys.executable
# Cold start is model load (~10-25 s) plus one gigapixel decode; a warm
# encoding cache makes repeats fast. Generous, but bounded.
TAGGER_TIMEOUT_S = int(os.environ.get("FAA_TAGGER_TIMEOUT_S", "300"))


# --------------------------------------------------------------------------
# Review — every place progress waits on a person, in one list.
#
# Each gate reports what it is BLOCKING and what is DRAINABLE in the same
# response. That pairing is the point: "128 blocking" reads as "be patient",
# "128 blocking, 0 drainable" is instantly a deadlock. A gate that cannot
# measure its drain reports `drainable: null`, never 0 — "we could not check"
# and "we checked, it is empty" are opposite findings.
#
# Nothing here is a work queue. Growth does not wait on it, no row expires,
# and an unread list has no consequence.
# --------------------------------------------------------------------------


def _acquisition_gate() -> gates.Gate:
    """Works acquired autonomously that nobody has looked at yet."""
    rows = store.acquisitions_since_epoch()
    unreviewed = [r for r in rows if not r["reviewed"]]
    return gates.Gate(
        name="unreviewed_acquisitions",
        label="Acquired but not yet looked at",
        blocking=len(unreviewed),
        drainable=len(unreviewed),
        clears_by="marking a work reviewed (or simply looking)",
        # These ids are work ids in the archive, not Wikidata Q-IDs.
        item_kind="held_work",
        note=(
            "Purely informational — grant G55 does not wait on this. Nothing "
            "acquires more slowly because this list is long."
        ),
        items=[
            {
                "id": r["work_id"],
                "title": r["title"],
                "artist_name": r["artist_name"],
                "acquired_at": r["acquired_at"],
                "why": "acquired autonomously, not yet reviewed",
            }
            for r in unreviewed
        ],
    )


def _variant_upgrade_gate() -> gates.Gate:
    """Better copies of works already held, awaiting an accept/reject."""
    if not VARIANT_UPGRADE_CSV.exists():
        return gates.Gate(
            name="variant_upgrades",
            label="Better copies of works already held",
            blocking=0,
            drainable=gates.UNMEASURED,
            clears_by="accepting or rejecting the upgrade",
            # Declared on BOTH branches. A gate whose item_kind depends on
            # whether its data happens to be present would tell the viewer a
            # different story on an empty day than on a busy one.
            item_kind="held_work",
            note="no candidate file present, so nothing could be counted",
        )
    undecided = [c for c in variant_upgrades().get("candidates", []) if not c.get("decision")]
    # A row whose proposed file has been deleted is NOT a pending decision.
    # Counting it as one is a latch: accepting is impossible, so the number
    # cannot go down by doing the thing the gate asks for, and the only
    # mechanism that clears it -- re-running the detector -- is invoked by
    # nothing. The quarantine purge that deletes these files is precisely the
    # process that ought to trigger it.
    pending = [c for c in undecided if c.get("candidate_present")]
    stale = [c for c in undecided if not c.get("candidate_present")]
    note = (
        "The detector reads a staging tree this app does not control, so rows "
        "go stale on their own — a quarantine purge deletes candidates on its "
        "TTL. Stale rows are excluded from the count above rather than "
        "presented as decisions nobody can make."
    )
    if stale:
        note += (
            f" {len(stale)} row(s) name a file that is no longer on disk; "
            f"clear them by re-running the detector: {VARIANT_DETECT_COMMAND}"
        )
    return gates.Gate(
        name="variant_upgrades",
        label="Better copies of works already held",
        blocking=len(pending),
        drainable=len(pending),
        clears_by="accepting or rejecting the upgrade",
        # `existing_wid` is an archive work id, not a Wikidata Q-ID.
        item_kind="held_work",
        note=note,
        items=[
            {
                "id": c.get("existing_wid", ""),
                "title": c.get("title", ""),
                "artist_name": c.get("artist_name", ""),
                "why": "a higher-quality copy of a work already held",
            }
            for c in pending
        ],
    )


def _all_gates() -> list[gates.Gate]:
    out = [_acquisition_gate(), _variant_upgrade_gate()]
    out.extend(gates.frontier_gates(store.known_artist_qids()))
    return out


def _data_concerns_summary() -> dict[str, Any]:
    queue = _dynamic_queue("data-concerns")
    assert queue is not None
    available = bool(queue.get("available", True))
    return {
        "queue_key": "data-concerns",
        "label": queue["name"],
        "available": available,
        "count": len(queue["work_ids"]) if available else None,
        "blocking": False,
        "note": (
            queue.get("note")
            if available
            else queue.get("unavailable_reason") or "ratings log could not be read"
        ),
    }


@app.get("/review")
def review_summary() -> dict:
    """Every gate, with its blocking count beside its drainable count."""
    found = _all_gates()
    # One definition of "deadlocked" and "unmeasured", computed by Gate.summary()
    # and consumed here. A second copy of the rule in this endpoint would drift
    # from the first the moment either changed — and drifted silently, since
    # both would keep returning plausible numbers.
    summaries = [g.summary() for g in found]
    # Where the owner's decisions were read from. Every gate below filters on
    # that record, so a gate count is only meaningful if the record was
    # readable — an unreadable one re-presents everything already decided while
    # every number on the page still looks plausible.
    sources = gates.decisions_sources()
    return {
        "gates": summaries,
        "total_blocking": sum(s["blocking"] for s in summaries),
        "total_drainable": sum(s["drainable"] for s in summaries if s["drainable_measured"]),
        "unmeasured_gates": [s["name"] for s in summaries if not s["drainable_measured"]],
        "deadlocked_gates": [s["name"] for s in summaries if s["deadlocked"]],
        "decisions_sources": sources,
        "decisions_unreadable": [
            s["name"] for s in sources if not s["exists"] or s["records"] is None
        ],
        "data_concerns": _data_concerns_summary(),
    }


CANDIDATE_IMAGE_MAX = 1400

# Wikimedia asks for a User-Agent naming the tool and a way to reach its
# operator, and rate-limits anonymous-looking clients harder. The first version
# of this proxy sent "FineArtArchive/0.3 (companion-app)" with no contact and
# got HTTP 429 on roughly half the cards -- which the UI could only render as a
# broken image. A contact fixes that; Wikimedia's User-Agent policy accepts a
# project URL as the contact, so the default names the repository rather than a
# personal address. To use an email contact, set FAA_CONTACT_UA to a complete
# User-Agent containing the client name, version, and email address.
CANDIDATE_UA_DEFAULT = (
    "FineArtArchive/0.3 (companion-app; +https://github.com/stranske/Fine-Art-Archive)"
)
CANDIDATE_UA = os.environ.get("FAA_CONTACT_UA", CANDIDATE_UA_DEFAULT)

# At most this many outbound image fetches at once. A card asks for seven
# images the moment it renders, and paging through the queue multiplies that;
# firing them all in parallel is what turned a polite fetch into a burst that
# Wikimedia refused. Cached images never reach this gate.
_CANDIDATE_FETCH_SLOTS = threading.BoundedSemaphore(2)
_COMMONS_HOST = "commons.wikimedia.org"
# Maximum wall-clock seconds one review_candidate_image call may occupy a
# worker thread. Three 30 s attempts + backoffs can reach ~100 s otherwise.
_CANDIDATE_FETCH_DEADLINE_S = 60.0


def _fetch_candidate_bytes(url: str, *, tries: int = 3, deadline: float | None = None) -> bytes:
    """GET an image, retrying on the throttling responses rather than failing.

    429 and 503 mean "ask again later", not "this image is unavailable", so
    surfacing them as an error was reporting a temporary condition as a
    permanent one. `Retry-After` is honoured when the server sends it.
    """
    last: Exception | None = None
    for attempt in range(tries):
        remaining = (deadline - time.monotonic()) if deadline is not None else None
        if remaining is not None and remaining <= 0:
            raise TimeoutError("image fetch deadline exceeded")
        per_attempt = min(30.0, remaining) if remaining is not None else 30.0
        try:
            with _CANDIDATE_FETCH_SLOTS:
                req = urllib.request.Request(url, headers={"User-Agent": CANDIDATE_UA})
                with urllib.request.urlopen(req, timeout=per_attempt) as r:
                    return r.read(24 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (429, 503) or attempt == tries - 1:
                raise
            wait = 1.5 * (2**attempt)
            with suppress(TypeError, ValueError):
                wait = max(wait, float(exc.headers.get("Retry-After") or 0))
            time.sleep(min(wait, 8.0))
        except Exception as exc:  # noqa: BLE001 - many network shapes
            last = exc
            if attempt == tries - 1:
                raise
            time.sleep(1.0 * (attempt + 1))
    raise last if last else RuntimeError("fetch failed")


@app.get("/review/candidate/{qid}/image")
def review_candidate_image(qid: str, width: int = 700) -> Response:
    """A cached, downscaled rendition of a frontier candidate's image.

    The approval card used to point `<img src>` straight at the candidate's
    Commons URL, which is the FULL ORIGINAL — Rufino Tamayo's arrived as
    3296x1694 and 1.7 MB, six per card, to be painted into a 150 px box. The
    card looked empty on arrival because it was still downloading megabytes it
    was about to throw away, and judging an unfamiliar painter from a blank
    grey square is not a judgement anyone can make.

    Held works have gone through `_serve_resized` for exactly this reason since
    the gallery was built. Candidates are not in the archive and have no
    sidecar, so they never got it. This is that same treatment for the
    pre-acquisition case.

    The URL is looked up from the frontier by Q-ID rather than accepted from
    the caller: an endpoint that fetches whatever URL it is handed is an SSRF,
    and this one can only ever fetch an image the discovery pipeline already
    chose.
    """
    if not re.fullmatch(r"Q[1-9][0-9]{0,11}", qid):
        raise HTTPException(400, "qid must look like Q12345")
    width = max(120, min(int(width), CANDIDATE_IMAGE_MAX))

    src_url = gates.candidate_image_url(qid)
    if not src_url:
        raise HTTPException(404, f"no candidate image for {qid}")
    if not src_url.lower().startswith(("http://", "https://")):
        raise HTTPException(502, "candidate image URL has a disallowed scheme")

    IMAGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{qid}|{src_url}|{width}".encode()).hexdigest()[:24]
    cache_p = IMAGE_CACHE_DIR / f"cand_{key}.jpg"
    if not cache_p.exists():
        # Ask the source for a scaled rendition where it can make one. Commons
        # honours ?width= and returns ~127 KB instead of 1.7 MB, which is the
        # difference between a card that paints and one that does not.
        fetch_url = src_url
        if _COMMONS_HOST in src_url and "width=" not in src_url:
            fetch_url = f"{src_url}{'&' if '?' in src_url else '?'}width={width}"
        try:
            raw = _fetch_candidate_bytes(
                fetch_url, deadline=time.monotonic() + _CANDIDATE_FETCH_DEADLINE_S
            )
        except urllib.error.HTTPError as exc:
            # Throttling survived the retries. 503 tells the browser this is
            # temporary and worth asking for again; 502 would have it cache a
            # broken image for the rest of the session.
            if exc.code in (429, 503):
                raise HTTPException(
                    503,
                    "source is throttling; retry shortly",
                    headers={"Retry-After": "3"},
                ) from exc
            raise HTTPException(502, f"could not fetch candidate image: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - many network shapes
            raise HTTPException(502, f"could not fetch candidate image: {exc}") from exc
        try:
            from PIL import Image

            Image.MAX_IMAGE_PIXELS = None
            with Image.open(io.BytesIO(raw)) as im:
                im.thumbnail((width, width), Image.Resampling.LANCZOS)
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")  # type: ignore[assignment]
                im.save(cache_p, "JPEG", quality=85, optimize=True)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"could not decode candidate image: {exc}") from exc
    return FileResponse(
        cache_p,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


#: Roots a variant-upgrade candidate file may legitimately live under. The
#: path comes from a CSV this app does not write, so it is treated as untrusted
#: and must resolve inside one of these or it is refused.
VARIANT_CANDIDATE_ROOTS = (
    ART_WORKS_ROOT,
    env_path("FAA_STAGING_ROOT", ART_WORKS_ROOT.parent / "staging_acquisitions"),
    env_path("FAA_QUARANTINE_ROOT", ART_WORKS_ROOT.parent / "quarantine"),
)


@app.get("/variant_upgrades/{existing_wid}/candidate_image")
def variant_candidate_image(
    existing_wid: str,
    max: int = Query(900, ge=64, le=12288, description="Longest side in pixels"),
) -> Response:
    """The proposed replacement file, so the swap can be judged by eye.

    The upgrade decision is "is this copy better than the one I hold", and the
    view offered megabyte counts and a ratio to answer it. A number cannot show
    that the larger file is a different crop, a colour-shifted scan, or the
    wrong painting — which is the whole reason a person is being asked.

    The path is read from the detector's CSV by work id, never from the caller,
    and must resolve inside a known root: this endpoint reads local files, so
    an unchecked path would be an arbitrary-file-read.
    """
    try:
        store.validate_work_id(existing_wid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not VARIANT_UPGRADE_CSV.exists():
        raise HTTPException(404, "no variant upgrade candidates on file")
    raw_path = ""
    with open(VARIANT_UPGRADE_CSV, encoding="utf-8", newline="") as fh:
        for row in _csv.DictReader(fh):
            if row.get("existing_wid") == existing_wid:
                raw_path = (row.get("candidate_path") or "").strip()
                break
    if not raw_path:
        raise HTTPException(404, f"no candidate file recorded for {existing_wid}")

    candidate = Path(raw_path).expanduser().resolve(strict=False)
    if not any(
        candidate.is_relative_to(root.resolve(strict=False)) for root in VARIANT_CANDIDATE_ROOTS
    ):
        raise HTTPException(403, "candidate path is outside the permitted roots")
    if not candidate.is_file():
        raise HTTPException(404, "candidate file is not on disk")
    return _serve_resized(candidate, f"variant_{existing_wid}", max)


@app.get("/review/works")
def review_works(limit: int = 400, source: str = "approved") -> dict:
    """Individual works released by an artist approval, awaiting a look.

    Approving an artist says the painter belongs in the archive. It does not
    say every canvas does, and this is the screen that separates the two — the
    last point at which a particular picture can be refused without refusing
    its painter.
    """
    if limit < 1:
        raise HTTPException(400, "limit must be >= 1")
    if source not in {"approved", "routed", "rights"}:
        raise HTTPException(400, "source must be 'approved', 'routed' or 'rights'")
    approved = gates.load_allowlisted_artists()
    decided = gates.load_work_decisions()
    rows = gates.works_awaiting_look(approved, decided=decided, source=source)
    rejected = sum(1 for d in decided.values() if d == "reject")
    return {
        "total": len(rows),
        "already_decided": len(decided),
        "already_rejected": rejected,
        "approved_artists": len(approved),
        "source": source,
        "returned": len(rows[:limit]),
        "works": rows[:limit],
    }


class WorkDecisionIn(BaseModel):
    decision: Literal["keep", "reject", "force"]
    title: str = Field(default="", max_length=300)
    note: str = Field(default="", max_length=500)
    reviewer: str = Field(default="tim", max_length=80)


@app.post("/review/works/{work_qid}/decision")
def work_decision(work_qid: str, body: WorkDecisionIn) -> dict:
    """Keep or reject ONE work, without touching its artist.

    A reject is sticky: it records that this picture was seen and refused, so
    the growth tick never proposes it again. Rejecting a work leaves the artist
    approved and every other work by them untouched.

    `force` is the deferral override — acquire this one despite the size floor
    or the throughput floor. Those thresholds are deliberately blunt; this is
    where a person overrules them for a particular picture.
    """
    if not re.fullmatch(r"Q[1-9][0-9]{0,11}", work_qid):
        raise HTTPException(400, "work_qid must look like Q12345")
    gates.append_work_decision(
        work_qid,
        decision=body.decision,
        title=body.title,
        note=body.note,
        reviewer=body.reviewer,
        ts=datetime.now(UTC).isoformat(),
    )
    decided = gates.load_work_decisions()
    return {
        "work_qid": work_qid,
        "decision": body.decision,
        "decided": len(decided),
        "rejected": sum(1 for d in decided.values() if d == "reject"),
    }


@app.get("/review/artists")
def review_artists(limit: int = 500) -> dict:
    """Artists awaiting a decision, one row per ARTIST rather than per work.

    The per-work view is the wrong unit for this gate. Approving an artist
    releases every work by them, so 219 held works are really 116 decisions —
    and asking someone to click 219 times for 116 outcomes is how a review
    surface becomes the backlog it was built to avoid.

    Ordered by how many works each decision releases, so the same number of
    clicks buys the most.
    """
    if limit < 1:
        raise HTTPException(400, "limit must be >= 1")
    by_artist: dict[str, dict] = {}
    for gate in _all_gates():
        if gate.name not in {"new_artist", "routed_to_review"}:
            continue
        for item in gate.items:
            qid = item.get("artist_qid")
            if not qid:
                continue
            entry = by_artist.setdefault(
                qid,
                {
                    "artist_qid": qid,
                    "artist_label": item.get("artist_label") or "",
                    "artist_description": item.get("artist_description") or "",
                    "works": [],
                    "gates": set(),
                },
            )
            entry["gates"].add(gate.name)
            if not entry["artist_label"] and item.get("artist_label"):
                entry["artist_label"] = item["artist_label"]
            entry["works"].append(
                {
                    "id": item.get("id"),
                    "title": item.get("title"),
                    "image_url": item.get("image_url"),
                    "sitelinks": item.get("sitelinks"),
                    "ready": item.get("would_pass_now", True),
                    "gate": gate.name,
                }
            )

    rows = []
    for entry in by_artist.values():
        gate_names = entry["gates"]
        entry["gates"] = sorted(gate_names)
        entry["n_works"] = len(entry["works"])
        # Split what this decision RELEASES from what it does not. Approving an
        # artist clears the new-artist gate only; a work the screener sent to
        # review for a different reason -- a flagged subject, say -- stays held
        # and needs its own call. Reporting one total for both would promise a
        # release the decision cannot deliver, which is the same mistake as a
        # gate counting one population and draining another.
        entry["n_released"] = sum(1 for w in entry["works"] if w.get("gate") == "new_artist")
        entry["n_held_elsewhere"] = entry["n_works"] - entry["n_released"]
        # Most-informative work first: the one with the widest coverage is the
        # one most likely to show what this painter actually looks like.
        entry["works"].sort(key=lambda w: -(w.get("sitelinks") or 0))
        rows.append(entry)
    # Sort by what a decision actually RELEASES, so the clicks that buy the
    # most come first -- not by works held, which includes ones it cannot free.
    rows.sort(key=lambda e: (-e["n_released"], -e["n_works"], e["artist_label"] or e["artist_qid"]))

    decided = gates.load_allowlisted_artists()
    return {
        "total_artists": len(rows),
        "total_works": sum(r["n_works"] for r in rows),
        "already_decided": len(decided),
        "returned": len(rows[:limit]),
        "artists": rows[:limit],
    }


@app.get("/review/{gate_name}")
def review_gate(gate_name: str, limit: int = 200) -> dict:
    """The items one gate is holding."""
    if limit < 1:
        raise HTTPException(400, "limit must be >= 1")
    for g in _all_gates():
        if g.name == gate_name:
            payload = g.summary()
            payload["returned"] = len(g.items[:limit])
            payload["items"] = g.items[:limit]
            return payload
    raise HTTPException(404, f"no gate named {gate_name!r}")


class ArtistDecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    artist_name: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=500)
    reviewer: str = Field(default="tim", max_length=80)


@app.post("/review/artists/{artist_qid}/decision")
def artist_decision(artist_qid: str, body: ArtistDecisionIn) -> dict:
    """Approve (or reject) an artist the archive does not yet hold.

    This is the drain for the new-artist gate. Without it that gate has no exit
    at all: auto-accept refuses unrepresented artists and routes them to a view
    that nothing reads back, so the archive can only ever get deeper.
    """
    if not re.fullmatch(r"Q[1-9][0-9]{0,11}", artist_qid):
        raise HTTPException(400, "artist_qid must look like Q12345")
    gates.append_allowlist(
        artist_qid,
        decision=body.decision,
        artist_name=body.artist_name,
        note=body.note,
        reviewer=body.reviewer,
        ts=datetime.now(UTC).isoformat(),
    )
    allow = gates.load_allowlisted_artists()
    return {
        "artist_qid": artist_qid,
        "decision": body.decision,
        "approved_artists": len(allow),
    }


@app.post("/works/{work_id}/propose_tags")
def propose_tags(work_id: str) -> dict:
    """Run the CLIP tagger for one work and return what it proposed."""
    try:
        store.validate_work_id(work_id)
    except ValueError:
        raise HTTPException(400, "invalid work_id") from None
    if not TAGGER_SCRIPT.exists():
        raise HTTPException(
            503,
            f"tagger not available: {TAGGER_SCRIPT} not found. Set "
            f"FAA_TAGGER_SCRIPT to vision_tag_works.py.",
        )
    cmd = [TAGGER_PYTHON, str(TAGGER_SCRIPT), "--wid", work_id, "--json", "--apply"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=TAGGER_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, f"tagger timed out after {TAGGER_TIMEOUT_S}s") from None
    except OSError:
        raise HTTPException(503, "tagger could not be started") from None
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-4:]
        raise HTTPException(500, "tagger failed: " + " / ".join(tail))
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        tail = (proc.stderr or "").strip().splitlines()[-4:]
        raise HTTPException(500, "tagger produced no JSON: " + " / ".join(tail)) from None

    if (
        not isinstance(payload, dict)
        or ("works" in payload and not isinstance(payload["works"], list))
        or any(
            not isinstance(work, dict)
            or ("proposals" in work and not isinstance(work["proposals"], list))
            for work in (payload.get("works") or [])
        )
        or ("gate" in payload and not isinstance(payload["gate"], dict))
        or (
            "tags_enabled" in payload.get("gate", {})
            and not isinstance(payload["gate"]["tags_enabled"], list)
        )
    ):
        raise HTTPException(500, "tagger produced invalid JSON structure")
    works = payload.get("works") or []
    w = works[0] if works else {}
    # No cache to invalidate: store keys sidecar reads on the file's
    # (mtime, size) signature, so the subprocess's write is picked up on the
    # next read without help.
    return {
        "work_id": work_id,
        "model": payload.get("model"),
        "written": w.get("written", False),
        "error": w.get("error"),
        "proposals": w.get("proposals") or [],
        "clip_tags_added": w.get("clip_tags_added", 0),
        "genre": w.get("genre"),
        "genre_source": w.get("genre_source"),
        # Surfaced so the UI can explain an empty result: most of the taxonomy
        # is deliberately suppressed by the calibration quality gate.
        "tags_enabled": (payload.get("gate") or {}).get("tags_enabled") or [],
        "elapsed_ms": w.get("elapsed_ms"),
    }


# --------------------------------------------------------------------------
# Saved playlists + device feed
#
# One saved selection drives BOTH delivery paths, so an SD card and a network
# feed can never disagree about what a playlist means. Feeds resolve their query
# live on every request rather than freezing a list of work_ids: a work that
# gains a matching tag tomorrow joins the feed with no action from anyone, which
# is the whole reason the spec is what gets saved.
# --------------------------------------------------------------------------
EINK_PLAYLISTS = env_path("FAA_EINK_PLAYLISTS", REPO_ROOT / "data" / "eink_playlists.json")
_playlists = _eink.PlaylistStore(EINK_PLAYLISTS)


class SavePlaylistIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    spec: dict = Field(default_factory=dict)
    target: str = "gooddisplay-315-diy"
    dither: str = "floyd-steinberg"
    fit: str | None = None
    interval: str = "daily"
    id: str | None = None  # present = update in place


def _resolve_playlist(pl, sidecars: list[tuple[str, dict]] | None = None) -> list[dict]:
    """Run a saved playlist's query against the archive as it is right now."""
    try:
        spec = _eink.PlaylistSpec.from_dict(pl.spec)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"playlist {pl.id}: {exc}") from exc
    sidecars = _all_sidecars() if sidecars is None else sidecars
    try:
        res = _build_eink_playlist(
            sidecars,
            spec,
            ratings=_cached_ratings(),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, f"playlist {pl.id}: {exc}") from exc
    by_id = dict(sidecars)
    from fine_art_archive.eink.playlist import _artist_of, parse_year, source_year

    out = []
    for wid in res.work_ids:
        sc = by_id.get(wid) or {}
        # A feed must only advertise works it can actually serve, or a device
        # polling `next` walks into a 404 and shows nothing.
        if _eink_master(wid) is None:
            continue
        out.append(
            {
                "work_id": wid,
                "title": sc.get("title") or "",
                "artist": _artist_of(sc),
                "year": parse_year(source_year(sc)),
            }
        )
    return out


def _get_playlist_or_404(playlist_id: str):
    pl = _playlists.get(playlist_id)
    if pl is None:
        raise HTTPException(404, f"no playlist {playlist_id!r}")
    return pl


def _render_feed_image(pl, work_id: str, request: Request) -> Response:
    from PIL import Image

    master = _eink_master(work_id)
    if master is None:
        raise HTTPException(404, f"no local master for {work_id}")
    try:
        tgt = _eink.get_target(pl.target)
    except KeyError as exc:
        raise HTTPException(404, f"playlist {pl.id}: {exc}") from exc
    try:
        fit = _eink.coerce_fit(pl.fit) or tgt.fit
    except ValueError as exc:
        raise HTTPException(400, f"playlist {pl.id}: {exc}") from exc
    try:
        with Image.open(master) as im:
            evidence = _eink.render_evidence(im)
            # Fingerprint the palette used for this response before If-None-Match
            # so colour or measured changes invalidate prior validators.
            response_palette = tgt.palette
            etag = _eink.item_etag(
                work_id,
                tgt.key,
                pl.dither,
                master.stat().st_mtime,
                fit=fit,
                render_strategy=evidence.strategy,
                palette_identity=_eink.palette_fingerprint(response_palette),
            )
            if request.headers.get("if-none-match") == etag:
                return Response(
                    status_code=304,
                    headers={
                        "ETag": etag,
                        "Cache-Control": "public, max-age=300",
                        "X-Render-Strategy": evidence.strategy,
                    },
                )
            im.draft("RGB", (tgt.width * 2, tgt.height * 2))
            out = _eink.render_for_target(
                im,
                tgt,
                fit=fit,
                method=pl.dither,
                strategy=evidence.strategy,
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"render failed: {exc}") from exc
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return Response(
        buf.getvalue(),
        media_type="image/png",
        headers={
            "ETag": etag,
            # Short cache: a panel refreshing hourly should not re-download an
            # unchanged image, but the feed must still pick up a re-master.
            "Cache-Control": "public, max-age=300",
            "X-Work-Id": work_id,
            "X-Render-Strategy": evidence.strategy,
            "X-Palette-Measured": str(response_palette.measured),
        },
    )


@app.get("/eink/playlists")
def eink_playlists() -> dict:
    out = []
    # One corpus scan for the whole list — not one scan per saved playlist.
    sidecars = _all_sidecars()
    for pl in _playlists.list():
        d = pl.as_dict()
        try:
            d["resolved_count"] = len(_resolve_playlist(pl, sidecars))
        except HTTPException as exc:
            d["resolved_count"] = None
            d["error"] = exc.detail
        d["feed_url"] = f"/feed/{pl.id}/current"
        d["manifest_url"] = f"/feed/{pl.id}/manifest.json"
        out.append(d)
    return {"playlists": out, "intervals": sorted(_eink.INTERVALS)}


@app.post("/eink/playlists")
def eink_save_playlist(body: SavePlaylistIn) -> dict:
    try:
        _eink.PlaylistSpec.from_dict(body.spec)  # validate before storing
        _eink.get_target(body.target)
        fit = _eink.coerce_fit(body.fit)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if body.interval not in _eink.INTERVALS:
        raise HTTPException(400, f"interval must be one of {sorted(_eink.INTERVALS)}")
    if body.dither not in ("none", "floyd-steinberg", "atkinson"):
        raise HTTPException(
            400,
            f"dither must be one of none|floyd-steinberg|atkinson; got {body.dither!r}",
        )

    if body.id:
        from dataclasses import replace

        pl = replace(
            _get_playlist_or_404(body.id),
            name=body.name,
            spec=body.spec,
            target=body.target,
            dither=body.dither,
            fit=fit,
            interval=body.interval,
        )
    else:
        pl = _eink.SavedPlaylist.new(
            body.name,
            body.spec,
            target=body.target,
            dither=body.dither,
            fit=fit,
            interval=body.interval,
        )
    # Validate the actual selection before creating or overwriting a saved spec.
    resolved_count = len(_resolve_playlist(pl))
    _playlists.save(pl)
    d = pl.as_dict()
    d["resolved_count"] = resolved_count
    d["feed_url"] = f"/feed/{pl.id}/current"
    return d


@app.delete("/eink/playlists/{playlist_id}")
def eink_delete_playlist(playlist_id: str) -> dict:
    if not _playlists.delete(playlist_id):
        raise HTTPException(404, f"no playlist {playlist_id!r}")
    return {"deleted": playlist_id}


@app.get("/feed/{playlist_id}/manifest.json")
def feed_manifest(playlist_id: str, request: Request) -> dict:
    pl = _get_playlist_or_404(playlist_id)
    base = str(request.base_url).rstrip("/")
    return _eink.build_manifest(pl, _resolve_playlist(pl), base_url=base)


@app.get("/feed/{playlist_id}/current")
def feed_current(
    playlist_id: str, request: Request, offset: int = Query(0, ge=0, le=64)
) -> Response:
    """The one URL a dumb panel can poll forever and still see a gallery.

    Which work this returns is computed from the clock, not from server state,
    so it is idempotent, survives a reboot at either end, and two frames on the
    same feed stay in step. `offset` shifts a second frame to a different work.
    """
    pl = _get_playlist_or_404(playlist_id)
    items = _resolve_playlist(pl)
    if not items:
        raise HTTPException(404, "playlist resolves to no works with local images")
    idx = _eink.rotation_index(len(items), pl.interval, offset=offset)
    return _render_feed_image(pl, items[idx]["work_id"], request)


@app.get("/feed/{playlist_id}/image/{index}")
def feed_image(playlist_id: str, index: int, request: Request) -> Response:
    pl = _get_playlist_or_404(playlist_id)
    items = _resolve_playlist(pl)
    if not items:
        raise HTTPException(404, "playlist resolves to no works with local images")
    if not 0 <= index < len(items):
        raise HTTPException(404, f"index {index} out of range (0..{len(items) - 1})")
    return _render_feed_image(pl, items[index]["work_id"], request)


@app.get("/feed/{playlist_id}/next")
def feed_next(playlist_id: str, request: Request, after: str | None = None) -> dict:
    """Cursor-style pull, for devices that DO track position.

    Shaped after BLOOMIN8's documented schedule-pull: the device wakes, asks
    what to show next, gets a URL, displays it, sleeps. Returns JSON rather than
    the image so the device can decide whether it already has that work.
    """
    pl = _get_playlist_or_404(playlist_id)
    items = _resolve_playlist(pl)
    if not items:
        raise HTTPException(404, "playlist resolves to no works with local images")
    ids = [i["work_id"] for i in items]
    nxt = (ids.index(after) + 1) % len(ids) if after in ids else 0
    base = str(request.base_url).rstrip("/")
    it = items[nxt]
    return {
        "playlist_id": pl.id,
        "index": nxt,
        "count": len(items),
        "work_id": it["work_id"],
        "title": it["title"],
        "artist": it["artist"],
        "year": it["year"],
        "image_url": f"{base}/feed/{pl.id}/image/{nxt}",
        "next_after": it["work_id"],
    }


@app.post("/works/{work_id}/subject_action")
def subject_action(work_id: str, body: SubjectActionIn) -> dict:
    if body.action not in {"confirm", "reject", "add", "reset", "freetext_review"}:
        raise HTTPException(400, f"unknown action: {body.action!r}")
    tag_action = body.action in {"confirm", "reject", "add", "reset"}
    if tag_action and (not body.tag or ":" not in body.tag):
        raise HTTPException(400, "tag required (format 'group:id')")
    sc_path = _sidecar_path_checked(work_id)
    if not sc_path.exists():
        raise HTTPException(404, f"no sidecar for {work_id}")
    event = {
        "ts": _now(),
        "work_id": work_id,
        "action": body.action,
        "tag": body.tag or None,
        "text": body.text or None,
        "reviewer": body.reviewer,
    }

    with _sidecar_file_lock(sc_path):
        original_sc = json.loads(sc_path.read_text())
        sc = json.loads(json.dumps(original_sc))
        if body.action == "freetext_review":
            subj = sc.setdefault("subject", {})
            notes = subj.setdefault("reviewer_notes", [])
            notes.append({"ts": _now(), "reviewer": body.reviewer, "text": body.text})
            _write_sidecar_atomic(sc_path, sc)
        else:
            subj = sc.setdefault(
                "subject",
                {
                    "content_tags": [],
                    "genre": "unknown",
                    "tag_method_version": "reviewer",
                    "last_tagged_at": _now(),
                },
            )
            tags = subj.setdefault("content_tags", [])
            idx = next((i for i, t in enumerate(tags) if t.get("id") == body.tag), None)
            now_ts = _now()
            if body.action == "confirm":
                if idx is None:
                    tags.append(
                        {
                            "id": body.tag,
                            "state": "confirmed",
                            "source": "reviewer",
                            "reviewer": body.reviewer,
                            "ts": now_ts,
                        }
                    )
                else:
                    tags[idx]["state"] = "confirmed"
                    tags[idx]["reviewer"] = body.reviewer
                    tags[idx]["ts"] = now_ts
            elif body.action == "reject":
                if idx is None:
                    tags.append(
                        {
                            "id": body.tag,
                            "state": "rejected",
                            "source": "reviewer",
                            "reviewer": body.reviewer,
                            "ts": now_ts,
                        }
                    )
                else:
                    tags[idx]["state"] = "rejected"
                    tags[idx]["reviewer"] = body.reviewer
                    tags[idx]["ts"] = now_ts
            elif body.action == "add":
                if idx is None:
                    tags.append(
                        {
                            "id": body.tag,
                            "state": "added",
                            "source": "reviewer",
                            "reviewer": body.reviewer,
                            "ts": now_ts,
                        }
                    )
                else:
                    tags[idx]["state"] = "added"
                    tags[idx]["reviewer"] = body.reviewer
                    tags[idx]["ts"] = now_ts
            elif body.action == "reset" and idx is not None:
                tags[idx]["state"] = "proposed"
                tags[idx].pop("reviewer", None)
            subj["needs_review"] = any(t.get("state") == "proposed" for t in tags)
            _write_sidecar_atomic(sc_path, sc)
        try:
            _append_subject_tag_event(event)
        except Exception:
            _write_sidecar_atomic(sc_path, original_sc)
            raise

    return {"ok": True, "event": event}


# --------------------------------------------------------------------------
# Image serving — masters can be 100+ MB so we always go through a resizer
# and cache. /works/{wid}/image?max=N returns a JPEG with longest side <= N.
# /works/{wid}/full returns the original master untouched (for download).
# --------------------------------------------------------------------------
def _master_path(work_id: str) -> Path | None:
    """Find the master file for a work_id. Tries Art/works/<wid>/master.*
    first (canonical post-Phase-3 location), then the sidecar's filename
    field as a fallback."""
    work_dir = _archive_work_dir_checked(work_id)
    if work_dir.is_dir():
        for f in work_dir.iterdir():
            if f.is_file() and sidecar.is_master_image(f.name):
                return _contained_master_filename(work_dir, f.name)
    # Fallback: read filename from sidecar (handles staging-only works)
    sc = _get_work_checked(work_id)
    if sc:
        fname = (sc.get("files") or {}).get("master", {}).get("filename")
        if fname:
            p = _contained_master_filename(work_dir, fname)
            if p.is_file():
                return p
    return None


def _serve_resized(src: Path, cache_stem: str, max: int) -> FileResponse:
    """Return a cached, resized JPEG of ``src`` (longest side ``max`` px)."""
    IMAGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    source_stat = src.stat()
    # A same-second replacement is a different image even when its whole-second
    # mtime matches the prior master. Keep the cache key aligned with the
    # source identity used elsewhere in this module: nanosecond mtime + size.
    cache_p = IMAGE_CACHE_DIR / (
        f"{cache_stem}_{max}_{source_stat.st_mtime_ns}_{source_stat.st_size}.jpg"
    )
    if not cache_p.exists():
        try:
            from PIL import Image
        except ImportError:
            raise HTTPException(500, "Pillow not installed") from None
        Image.MAX_IMAGE_PIXELS = None  # gigapixel Bruegel scans
        try:
            with Image.open(src) as im:
                im.thumbnail((max, max), Image.Resampling.LANCZOS)
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")  # type: ignore[assignment]
                im.save(cache_p, "JPEG", quality=85, optimize=True)
        except Exception as e:
            raise HTTPException(500, f"resize failed: {e}") from e
    return FileResponse(
        cache_p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"}
    )


@app.get("/works/{work_id}/image")
def work_image(
    work_id: str, max: int = Query(1600, ge=64, le=12288, description="Longest side in pixels")
):
    """Serve a resized JPEG of the master. Cached on disk."""
    master = _master_path(work_id)
    if master is None:
        raise HTTPException(404, f"no master image for {work_id}")
    return _serve_resized(master, work_id, max)


@app.get("/works/{work_id}/modality/{modality}/image")
def modality_image(
    work_id: str,
    modality: str,
    max: int = Query(1600, ge=64, le=12288, description="Longest side in pixels"),
):
    """Serve a resized JPEG of an imaging modality (VIS/IRR/XR/RS/UV). Cached."""
    w = _get_work_checked(work_id)
    if w is None:
        raise HTTPException(404, f"no sidecar for {work_id}")
    entry = next(
        (
            m
            for m in (w.get("modalities") or [])
            if str(m.get("modality", "")).lower() == modality.lower()
        ),
        None,
    )
    if entry is None or not entry.get("filename"):
        raise HTTPException(404, f"no {modality} modality for {work_id}")
    work_dir = _archive_work_dir_checked(work_id)
    src = _contained_master_filename(work_dir, str(entry["filename"]))
    if not src.is_file():
        raise HTTPException(404, f"{modality} file missing for {work_id}")
    return _serve_resized(src, f"{work_id}_mod_{modality.lower()}", max)


# --- DeepZoom gigapixel viewer -------------------------------------------
# The source tile pyramids (insidebruegel.net) are proxied through the app and
# cached locally on first view, so the browser can pan/zoom to full resolution
# (OpenSeadragon) without ever downloading a gigapixel flat file. Only the tiles
# a viewer actually looks at are fetched — polite to the source, and the cache
# becomes a durable local copy of what's been seen.
_DZ_TILE_HOST = "khmdata01.universumdigitalis.com"  # SSRF allowlist: the source


def _assert_allowed_tile_host(tile_base: str) -> None:
    """Allow exactly one host, compared after parsing.

    The previous guard was `if _DZ_TILE_HOST not in tile_base` — a substring
    test over the WHOLE URL, which three shapes defeat:

      * the host in the path      https://evil.example/khmdata01.universumdigitalis.com/
      * the host in the query     https://evil.example/?x=khmdata01.universumdigitalis.com
      * a suffix domain           https://khmdata01.universumdigitalis.com.evil.example/

    The third matters most: it needs no hand-edited sidecar, only a hostile or
    compromised upstream supplying a tile base. And because the fetched bytes
    are returned to the caller AND cached, this is a read primitive, not merely
    an outbound request.

    `hostname` (not `netloc`) is the right comparison: it strips the port and
    any embedded credentials, both of which are separately rejected below.
    """
    parsed = urllib.parse.urlparse(tile_base)
    if parsed.scheme != "https":
        raise HTTPException(502, "tile source must be https")
    if parsed.username or parsed.password:
        raise HTTPException(502, "tile source must not carry credentials")
    if (parsed.hostname or "").lower() != _DZ_TILE_HOST:
        raise HTTPException(502, "tile source not allowed")


_FID_RE = re.compile(r"^[A-Za-z0-9_]+$")
_TILE_RE = re.compile(r"^(\d{1,4})_(\d{1,4})\.jpe?g$")


@app.get("/works/{work_id}/deepzoom")
def deepzoom_manifest(work_id: str) -> dict:
    """Layer descriptors (id, label, full pixel size) for the zoom viewer."""
    w = _get_work_checked(work_id)
    if w is None:
        raise HTTPException(404, f"no sidecar for {work_id}")
    dz = w.get("deepzoom") or {}
    layers = [
        {
            "layer": e.get("layer"),
            "label": e.get("label"),
            "width": (e.get("dimensions_px") or [0, 0])[0],
            "height": (e.get("dimensions_px") or [0, 0])[1],
            "source": e.get("source"),
            "license": e.get("license"),
        }
        for e in (dz.get("layers") or [])
        if e.get("dimensions_px") and e.get("fid")
    ]
    return {"work_id": work_id, "tile_size": dz.get("tile_size") or 256, "layers": layers}


def _dz_layer_entry(work_id: str, layer: str) -> tuple[dict, dict]:
    w = _get_work_checked(work_id)
    if w is None:
        raise HTTPException(404, f"no sidecar for {work_id}")
    dz = w.get("deepzoom") or {}
    entry = next(
        (e for e in (dz.get("layers") or []) if str(e.get("layer", "")).lower() == layer.lower()),
        None,
    )
    if entry is None or not entry.get("fid"):
        raise HTTPException(404, f"no {layer} deepzoom layer for {work_id}")
    return dz, entry


_TILE_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}
# ZipFile keeps the central directory in memory, so holding the handle open turns
# every subsequent tile read into a seek — reopening per tile would re-parse a
# ~100k-entry directory each time. Small, bounded, and safe to share: reads of
# distinct members do not mutate shared state.
_dz_zip_cache: dict[str, Any] = {}


def _dz_container(work_id: str, layer: str) -> zipfile.ZipFile | None:
    """Open the work's archived tile container, if it has one.

    Tiles live in the archive as one container per layer beside the master
    (`deepzoom-<layer>.zip`), not as ~100k loose files — a full pyramid as
    individual files would be pathological inside a cloud-synced folder.
    """
    try:
        work_dir = _archive_work_dir_checked(work_id)
    except HTTPException:
        return None
    path = work_dir / f"deepzoom-{layer.lower()}.zip"
    key = str(path)
    cached = _dz_zip_cache.get(key)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        _dz_zip_cache.pop(key, None)
        return None
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return None
    if len(_dz_zip_cache) > 24:  # bound the open-handle set
        _dz_zip_cache.clear()
    _dz_zip_cache[key] = (mtime, zf)
    return zf


@app.get("/works/{work_id}/dz/{layer}/{level}/{tile}")
def deepzoom_tile(work_id: str, layer: str, level: int, tile: str) -> Response:
    """Serve one DeepZoom tile.

    Order of preference: the archived container (the archive owns the imagery),
    then the local proxy cache, then the source pyramid. Once a layer is packed
    into the archive this never touches the network.
    """
    dz, entry = _dz_layer_entry(work_id, layer)
    fid = str(entry["fid"])
    tile_base = str(dz.get("tile_base") or "")
    m = _TILE_RE.match(tile)
    if not m or not _FID_RE.match(fid) or not (0 <= level <= 24):
        raise HTTPException(404, "bad tile request")
    col, row = m.group(1), m.group(2)

    zf = _dz_container(work_id, layer)
    if zf is not None:
        try:
            return Response(
                zf.read(f"{level}/{col}_{row}.jpg"), media_type="image/jpeg", headers=_TILE_HEADERS
            )
        except KeyError:
            # Absent from the container. A handful of tiles genuinely do not
            # exist upstream, so fall through rather than 404 outright.
            pass

    cache_p = TILES_CACHE_DIR / fid / str(level) / f"{col}_{row}.jpg"
    if cache_p.exists():
        return FileResponse(cache_p, media_type="image/jpeg", headers=_TILE_HEADERS)

    _assert_allowed_tile_host(tile_base)
    url = f"{tile_base.rstrip('/')}/{fid}/{level}/{col}_{row}.jpg"
    req = urllib.request.Request(
        url, headers={"User-Agent": "Fine-Art-Archive/0.1 (private-archive)"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 (host-pinned)
            data = r.read()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"tile fetch failed: {type(exc).__name__}") from exc
    cache_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_p.with_suffix(f".tmp{os.getpid()}")
    tmp.write_bytes(data)
    tmp.replace(cache_p)
    return FileResponse(cache_p, media_type="image/jpeg", headers=_TILE_HEADERS)


@app.get("/works/{work_id}/full")
def work_full(work_id: str):
    """Serve the original master file as a download. Gigapixel masters (up to
    ~1.2 GP for the Bruegel scans) can't be rendered inline by any browser, so
    this is a download of the true original; use /works/{id}/image?max=8192 for
    an in-browser high-resolution view."""
    master = _master_path(work_id)
    if master is None:
        raise HTTPException(404, f"no master image for {work_id}")
    return FileResponse(
        master,
        filename=f"{work_id}{master.suffix}",
        headers={"Content-Disposition": f'attachment; filename="{work_id}{master.suffix}"'},
    )


# --------------------------------------------------------------------------
# Rating endpoints
# --------------------------------------------------------------------------
RATING_SCALE = {-2, -1, 0, 1, 2}

# Rating-reason taxonomy. Groups of toggleable chips that the UI renders.
# Single source of truth — UI fetches via /rating_taxonomy and renders
# dynamically. Add a chip here and the next page refresh shows it.
#
# Each chip selected by the user is stored as "group:chip" in the event
# log so the model can treat each group as a separate feature axis without
# name collisions.
RATING_TAXONOMY: list[dict] = [
    {
        "key": "image",
        "label": "Image quality",
        "help": "About the file itself (not the artwork)",
        "exclusive": False,
        "chips": [
            {"id": "low-res", "label": "Low resolution"},
            {"id": "color-cast", "label": "Color cast"},
            {"id": "scan-artifacts", "label": "Scan artifacts"},
            {"id": "crop-issue", "label": "Crop issue"},
            {"id": "watermark", "label": "Has watermark"},
            {"id": "looks-clean", "label": "Looks clean"},
        ],
    },
    {
        "key": "affect",
        "label": "Affect / mood",
        "help": "Pick all that apply — overlap is good signal",
        "exclusive": False,
        "has_freetext": True,
        "freetext_placeholder": "Other moods (free text — comma-separated is fine)",
        "chips": [
            {"id": "contemplative", "label": "Contemplative"},
            {"id": "joyful", "label": "Joyful"},
            {"id": "somber", "label": "Somber"},
            {"id": "melancholy", "label": "Melancholy"},
            {"id": "dramatic", "label": "Dramatic"},
            {"id": "peaceful", "label": "Peaceful"},
            {"id": "energetic", "label": "Energetic"},
            {"id": "kinetic", "label": "Kinetic"},
            {"id": "intimate", "label": "Intimate"},
            {"id": "mysterious", "label": "Mysterious"},
            {"id": "foreboding", "label": "Foreboding"},
            {"id": "surreal", "label": "Surreal"},
            {"id": "transcendent", "label": "Transcendent"},
            {"id": "monumental", "label": "Monumental"},
            {"id": "nostalgic", "label": "Nostalgic"},
            {"id": "austere", "label": "Austere"},
            {"id": "ornate", "label": "Ornate"},
            {"id": "whimsical", "label": "Whimsical"},
        ],
    },
    {
        "key": "familiarity",
        "label": "Familiarity",
        "help": "How well I already know this",
        "exclusive": True,
        "chips": [
            {"id": "iconic", "label": "Iconic"},
            {"id": "well-known", "label": "Well-known"},
            {"id": "under-known", "label": "Under-known"},
            {"id": "new-to-me", "label": "New to me"},
            {"id": "too-familiar", "label": "Too familiar"},
        ],
    },
    # NOTE: surface-fit chips removed from rate-time UI per Tim's feedback —
    # raters typically don't know aspect / contrast fit for a specific surface
    # when rating. This belongs to the automated display-fit pipeline (future
    # phase: aspect detection, auto-crop, contrast eval, per-surface scoring).
    {
        "key": "direction",
        "label": "What to do next",
        "help": "Signals to the recommender",
        "exclusive": False,
        "chips": [
            {"id": "more-by-artist", "label": "More by this artist"},
            {"id": "less-by-artist", "label": "Less by this artist"},
            {"id": "more-this-mood", "label": "More like this mood"},
            {"id": "learn-more", "label": "I'd like to learn more"},
            {"id": "skip-for-now", "label": "Skip in rotation"},
        ],
    },
    {
        "key": "data",
        "label": "Data concern",
        "help": "Routes to a fix queue, not the preference model",
        "exclusive": False,
        "chips": [
            {"id": "wrong-artist", "label": "Wrong artist"},
            {"id": "wrong-title", "label": "Wrong title"},
            {"id": "wrong-date", "label": "Wrong date"},
            {"id": "prefer-different-file", "label": "Want different file"},
        ],
    },
]

_VALID_CHIP_IDS = {f"{g['key']}:{c['id']}" for g in RATING_TAXONOMY for c in g["chips"]}
_CHIP_LABELS: dict[str, str] = {
    f"{g['key']}:{c['id']}": c["label"] for g in RATING_TAXONOMY for c in g["chips"]
}

# Kept for backwards compatibility with older single-select reason_codes.
LEGACY_REASON_CODES = {
    "",
    "poor_image_quality",
    "wrong_mood",
    "too_familiar",
    "not_for_this_surface",
    "love_it",
    "discover_more_like_this",
    "fits_e_ink",
    "fits_frame_tv",
}

SURFACES = {
    "companion-app",
    "eink-tela-285",
    "eink-inky-13",
    "frame-tv-65",
    "frame-tv-55",
    "ipad",
    "sd-card-batch",
    "review",
}


class RatingIn(BaseModel):
    """Single rating event.

    Per DECISIONS.md D004, default scheme is two-axis: subject quality +
    fit-for-me, each 1-5. Both are optional so a rater can record one axis
    without the other. The single-axis `rating` field (-2..+2) is kept for
    backwards compatibility with the brief unified-scale experiment; new
    UI submissions should send quality + fit instead.
    """

    # NOTE: per-axis range is 1-10 today (two-axis-10 scheme). Events log the
    # `scheme` field so older two-axis-5 events stay readable and a future
    # per-rater precision picker can let one rater use 5 while another uses 10.
    # Validation here is intentionally permissive (1-10) — the UI enforces
    # whatever precision the active scheme says.
    quality: int | None = Field(
        default=None,
        ge=1,
        le=10,
        strict=True,
        description="1-N (N from active scheme), 'how good this is as art'",
    )
    fit: int | None = Field(
        default=None,
        ge=1,
        le=10,
        strict=True,
        description="1-N (N from active scheme), 'want to see this in rotation'",
    )
    rating: int | None = Field(
        default=None,
        description="DEPRECATED single-axis -2..+2 (use quality + fit instead)",
    )
    rater: str = Field(default="tim")
    scheme: str = Field(
        default="two-axis-10",
        description="Records the precision in use (two-axis-5, two-axis-10, etc.) so the model can normalize across schemes",
    )
    surface: str = Field(default="companion-app")
    reason_code: str = Field(default="", description="DEPRECATED — use selected_reasons")
    selected_reasons: list[str] | None = Field(
        default=None,
        description=(
            'Toggled chip ids, format "group:chip" (e.g. "affect:somber"). '
            "Omit or pass null when the caller does not send chip state."
        ),
    )
    dwell_seconds: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        description="Seconds on the work before rating (signal, not ground truth)",
    )
    notes: str = Field(
        default="", max_length=1000, description="General 'what strikes you' free-text"
    )
    freetext_by_group: dict[str, str] = Field(
        default_factory=dict,
        description='Per-chip-group free-text (e.g. {"affect": "ironic, sublime"}) for moods/etc. not in the chip set',
    )


@app.get("/rating_taxonomy")
def rating_taxonomy() -> dict:
    """Chip groups the UI uses to render the rating panel.
    Single source of truth — edit RATING_TAXONOMY in api/main.py."""
    return {"groups": RATING_TAXONOMY}


@app.post("/works/{work_id}/rate")
def rate_work(work_id: str, body: RatingIn) -> dict:
    # At least one of {quality, fit, rating} must be provided.
    if body.quality is None and body.fit is None and body.rating is None:
        raise HTTPException(400, "must provide quality, fit, or rating")
    if body.rating is not None and body.rating not in RATING_SCALE:
        raise HTTPException(400, f"rating must be in {sorted(RATING_SCALE)}")
    if body.surface not in SURFACES:
        raise HTTPException(400, f"surface must be in {sorted(SURFACES)}")
    if body.reason_code and body.reason_code not in LEGACY_REASON_CODES:
        raise HTTPException(400, f"reason_code must be in {sorted(LEGACY_REASON_CODES)}")
    selected_reasons = body.selected_reasons
    if selected_reasons is not None:
        bad_chips = [r for r in selected_reasons if r not in _VALID_CHIP_IDS]
        if bad_chips:
            raise HTTPException(400, f"unknown chip ids: {bad_chips}")

    # Verify the work exists
    if _get_work_checked(work_id) is None:
        raise HTTPException(404, f"no sidecar for {work_id}")

    event = {
        "work_id": work_id,
        "rater": body.rater,
        "scheme": body.scheme,
        "surface": body.surface,
        "ts": _now(),
        "event_kind": "rating",
        "quality": body.quality,  # 1-N from scheme, or None
        "fit": body.fit,  # 1-N from scheme, or None
        "rating": body.rating,  # legacy single-axis -2..+2 or None
        "dwell_seconds": body.dwell_seconds,
        "reason_code": body.reason_code or None,  # legacy
        "selected_reasons": (list(selected_reasons) if selected_reasons is not None else None),
        "selected_reasons_explicit": selected_reasons is not None,
        "freetext_by_group": body.freetext_by_group or {},
        "notes": body.notes or None,
    }
    store.append_rating(event)
    return {"ok": True, "event": event, "total_ratings_for_work": store.count_ratings_for(work_id)}


# --------------------------------------------------------------------------
# Debug telemetry — used by the UI to report client-side state to the server
# without needing a working browser-side debugger. Append-only, gitignored.
# --------------------------------------------------------------------------
DEBUG_LOG = REPO_ROOT / "automation_logs" / "ui_debug.log"
DEBUG_LOG_MAX_BYTES = 256 * 1024
DEBUG_LOG_MAX_EVENT_BYTES = 16 * 1024
DEBUG_LOG_MAX_REQUEST_BYTES = 24 * 1024
_debug_log_lock = threading.Lock()


class DebugIn(BaseModel):
    where: str
    info: dict = Field(default_factory=dict)


async def _read_capped_debug_log_body(request: Request) -> bytes:
    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        total_bytes += len(chunk)
        if total_bytes > DEBUG_LOG_MAX_REQUEST_BYTES:
            raise HTTPException(
                413,
                (
                    "debug log request exceeds size limit "
                    f"({total_bytes} bytes > {DEBUG_LOG_MAX_REQUEST_BYTES} bytes)"
                ),
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_debug_log_body(raw_body: bytes) -> DebugIn:
    try:
        payload = json.loads(raw_body)
        if hasattr(DebugIn, "model_validate"):
            return DebugIn.model_validate(payload)
        return DebugIn.parse_obj(payload)
    except (json.JSONDecodeError, TypeError, ValidationError) as exc:
        raise HTTPException(422, "invalid debug log payload") from exc


@app.post("/debug/log")
async def debug_log(request: Request) -> dict:
    body = _parse_debug_log_body(await _read_capped_debug_log_body(request))
    DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
    event = {"ts": _now(), "where": body.where, **body.info}
    line = json.dumps(event, ensure_ascii=False)
    line_bytes = len((line + "\n").encode("utf-8"))
    if line_bytes > DEBUG_LOG_MAX_EVENT_BYTES:
        raise HTTPException(
            413,
            f"debug log event exceeds size limit ({line_bytes} bytes > {DEBUG_LOG_MAX_EVENT_BYTES} bytes)",
        )
    with _debug_log_lock:
        if DEBUG_LOG.exists() and DEBUG_LOG.stat().st_size + line_bytes > DEBUG_LOG_MAX_BYTES:
            rotated = DEBUG_LOG.with_suffix(".log.1")
            if rotated.exists():
                rotated.unlink()
            DEBUG_LOG.replace(rotated)
        with open(DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return {"ok": True}


@app.get("/works/{work_id}/ratings")
def work_ratings(work_id: str) -> dict:
    try:
        store.validate_work_id(work_id)
    except ValueError as exc:
        raise _bad_work_id(exc) from exc
    return {"work_id": work_id, "ratings": store.list_ratings_for(work_id)}


@app.get(
    "/works/{work_path:path}",
    operation_id="reject_invalid_nested_work_path_works__work_path__get",
)
@app.post(
    "/works/{work_path:path}",
    operation_id="reject_invalid_nested_work_path_works__work_path__post",
)
def reject_invalid_nested_work_path(work_path: str) -> None:
    work_id = work_path.split("/", 1)[0]
    try:
        store.validate_work_id(work_id)
    except ValueError as exc:
        raise _bad_work_id(exc) from exc
    raise HTTPException(404, f"no route for work path {work_path}")


@app.get("/ratings/recent")
def recent_ratings(limit: int = Query(20, ge=1, le=200)) -> dict:
    return {"ratings": store.recent_ratings(limit=limit)}


@app.get("/ratings/summary")
def ratings_summary() -> dict:
    return store.ratings_summary()


# --------------------------------------------------------------------------
# Variant upgrade review (#95) — surface candidates Tim can accept/reject;
# actual master swap is gated behind a per-decision grant in permissions.md.
# --------------------------------------------------------------------------
import csv as _csv  # noqa: E402  -- kept beside its only use (variant-upgrade endpoint)


@functools.lru_cache(maxsize=256)
def _image_dims_cached(path: Path, mtime_ns: int, size_bytes: int) -> str | None:
    """ "WxH" for a local image, or None. Header read only — never the full file."""
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = None
        with Image.open(path) as im:
            return f"{im.size[0]}x{im.size[1]}"
    except Exception:  # noqa: BLE001
        return None


def _image_dims(path: Path | None) -> str | None:
    """ "WxH" for a local image, or None.

    Keyed on mtime and size, never the path alone. Promoting a variant upgrade
    rewrites `works/<wid>/master.*` in place: same path, different pixels. A
    path-only cache would serve the superseded dimensions for the life of the
    process — and this value is exactly what the upgrade screen shows to justify
    the next swap. Size rides along because mtime resolution is not guaranteed
    to separate two writes in one tick.
    """
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return _image_dims_cached(path, st.st_mtime_ns, st.st_size)


# The cache moved to the inner function when mtime entered the key, but callers
# (and tests) already reach for `_image_dims.cache_clear()`. Keep that working
# rather than make every caller learn which of the two holds the cache.
_image_dims.cache_clear = _image_dims_cached.cache_clear  # type: ignore[attr-defined]
_image_dims.cache_info = _image_dims_cached.cache_info  # type: ignore[attr-defined]


def _variant_candidate_path(existing_wid: str) -> Path | None:
    """The proposed file for a work, from the detector CSV, or None."""
    if not existing_wid or not VARIANT_UPGRADE_CSV.exists():
        return None
    try:
        store.validate_work_id(existing_wid)
    except ValueError:
        return None
    with open(VARIANT_UPGRADE_CSV, encoding="utf-8", newline="") as fh:
        for row in _csv.DictReader(fh):
            if row.get("existing_wid") == existing_wid:
                raw = (row.get("candidate_path") or "").strip()
                if not raw:
                    return None
                cand = Path(raw).expanduser().resolve(strict=False)
                if any(
                    cand.is_relative_to(root.resolve(strict=False))
                    for root in VARIANT_CANDIDATE_ROOTS
                ):
                    return cand if cand.is_file() else None
                return None
    return None


def _label_variant_candidate(candidate: dict) -> None:
    """Fill a candidate row's title and artist from the archive, in place.

    Column names in the detector CSV belong to an external producer this app
    does not write. It emits `artist`; the review gate reads `artist_name`, so
    every gate item rendered a blank artist while the same row showed the name
    correctly in the upgrade table — one row, two readers, two guesses at a
    header neither of them owns.

    The archive owns both fields and is keyed by the one column that is load
    bearing here, `existing_wid`. So resolve from it first and treat the CSV as
    the fallback, accepting either spelling; both keys are then published so no
    downstream reader has to know which one the detector chose.
    """
    wid = candidate.get("existing_wid") or ""
    title = ""
    artist = ""
    if wid:
        try:
            work = _variant_upgrade_fallback_work(wid)
        except (ValueError, HTTPException):
            work = None
        if work:
            title = str(work.get("title") or "")
            block = work.get("artist")
            if isinstance(block, dict):
                artist = str(block.get("name") or "")
    title = title or str(candidate.get("title") or "")
    artist = artist or str(candidate.get("artist_name") or candidate.get("artist") or "")
    candidate["title"] = title
    candidate["artist"] = artist
    candidate["artist_name"] = artist


@app.get("/variant_upgrades")
def variant_upgrades() -> dict:
    if not VARIANT_UPGRADE_CSV.exists():
        return {"candidates": [], "decisions": []}
    with open(VARIANT_UPGRADE_CSV, encoding="utf-8", newline="") as _f:
        candidates = list(_csv.DictReader(_f))
    # Attach prior decisions
    decisions: dict[str, dict] = {}
    if VARIANT_UPGRADE_DECISIONS.exists():
        for line in VARIANT_UPGRADE_DECISIONS.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                if not isinstance(d, dict):
                    continue
                existing_wid = d.get("existing_wid")
                if not isinstance(existing_wid, str):
                    continue
                decisions[existing_wid] = d
            except json.JSONDecodeError:
                continue
    for c in candidates:
        d = decisions.get(c.get("existing_wid"))  # type: ignore[arg-type]
        c["decision"] = d.get("decision") if d else None
        c["decision_ts"] = d.get("ts") if d else None
        # Megabytes are a poor proxy for image quality: a bigger file can be a
        # looser JPEG of a SMALLER picture. The question this screen asks is
        # "is the candidate better", and pixels answer it where bytes cannot.
        try:
            c["existing_px"] = _image_dims(_master_path(c.get("existing_wid") or ""))
        except HTTPException:
            c["existing_px"] = None
        cand_path = _variant_candidate_path(c.get("existing_wid") or "")
        c["candidate_px"] = _image_dims(cand_path)
        # Whether the proposed file is STILL THERE. The detector writes this
        # CSV against a staging tree that keeps moving underneath it -- five of
        # six rows went missing within a day, and a quarantine purge removes
        # the rest on its TTL. A row whose file is gone is not a judgement
        # anyone can make; it is evidence the CSV is out of date, and counting
        # it as a pending decision is what left this gate showing work that
        # could never be done.
        c["candidate_present"] = cand_path is not None
        _label_variant_candidate(c)
    return {"candidates": candidates, "stale_command": VARIANT_DETECT_COMMAND}


def _variant_upgrade_fallback_work(existing_wid: str) -> dict | None:
    if store.get_manifest_row(existing_wid) is not None:
        return _manifest_placeholder_work(existing_wid)
    return store.get_work(existing_wid)


def _known_variant_upgrade_work_id(existing_wid: str) -> bool:
    if VARIANT_UPGRADE_CSV.exists():
        with open(VARIANT_UPGRADE_CSV, encoding="utf-8", newline="") as _f:
            for candidate in _csv.DictReader(_f):
                if candidate.get("existing_wid") == existing_wid:
                    return True
    try:
        return _variant_upgrade_fallback_work(existing_wid) is not None
    except ValueError as exc:
        raise _bad_work_id(exc) from exc


class UpgradeDecisionIn(BaseModel):
    decision: str = Field(..., description="accept | reject | defer")
    note: str = Field(default="", max_length=500)


@app.post("/variant_upgrades/{existing_wid}/decision")
def variant_upgrade_decision(existing_wid: str, body: UpgradeDecisionIn) -> dict:
    if body.decision not in {"accept", "reject", "defer"}:
        raise HTTPException(400, "decision must be accept/reject/defer")
    if not _known_variant_upgrade_work_id(existing_wid):
        raise HTTPException(404, f"unknown variant upgrade work: {existing_wid}")
    event = {
        "existing_wid": existing_wid,
        "decision": body.decision,
        "note": body.note or None,
        "ts": _now(),
    }
    VARIANT_UPGRADE_DECISIONS.parent.mkdir(parents=True, exist_ok=True)
    with open(VARIANT_UPGRADE_DECISIONS, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    return {
        "ok": True,
        "event": event,
        "next_steps": (
            "Decision logged. Promotion is gated — to actually swap the "
            "current master with the candidate, add a per-decision grant "
            "in permissions.md and run scripts/promote_variant_upgrade.py, "
            "which dry-runs by default. It re-checks that the candidate is "
            "the SAME work on Wikidata identity and refuses the swap if it "
            "is not, so an accept here is a request, not a guarantee."
            if body.decision == "accept"
            else "Decision logged; no file changes."
        ),
    }
