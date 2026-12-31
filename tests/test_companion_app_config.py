from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from fine_art_archive.api.config import (
    DEFAULT_ART_WORKS_ROOT,
    REPO_ROOT,
    env_path,
)


def _reload_api_modules():
    import fine_art_archive.api.config as api_config
    import fine_art_archive.api.main as api_main
    import fine_art_archive.api.store as api_store

    api_config = importlib.reload(api_config)
    api_store = importlib.reload(api_store)
    api_main = importlib.reload(api_main)
    return api_main, api_store


def test_companion_paths_resolve_from_env_roots(tmp_path: Path, monkeypatch) -> None:
    try:
        work_id = "env-root-work"
        art_root = tmp_path / "art-works"
        works = tmp_path / "sidecars"
        ratings_log = tmp_path / "ratings" / "ratings.jsonl"
        manifest_csv = tmp_path / "manifest.csv"
        image_cache = tmp_path / "image-cache"

        monkeypatch.setenv("FAA_ART_WORKS_ROOT", str(art_root))
        monkeypatch.setenv("FAA_STAGING_DIR", str(works))
        monkeypatch.setenv("FAA_RATINGS_LOG", str(ratings_log))
        monkeypatch.setenv("FAA_MANIFEST_CSV", str(manifest_csv))
        monkeypatch.setenv("FAA_IMAGE_CACHE_DIR", str(image_cache))

        (art_root / work_id).mkdir(parents=True)
        master = art_root / work_id / "master.jpg"
        master.write_bytes(b"fake-master")
        (works / work_id).mkdir(parents=True)
        (works / work_id / "meta.json").write_text(
            json.dumps(
                {
                    "work_id": work_id,
                    "title": "Env Root Work",
                    "files": {"master": {"filename": "master.jpg"}},
                }
            )
        )
        manifest_csv.write_text("work_id,title,artist_name\n")

        api_main, api_store = _reload_api_modules()
        client = TestClient(api_main.app)

        work_response = client.get(f"/works/{work_id}")
        assert work_response.status_code == 200
        assert work_response.json()["title"] == "Env Root Work"
        assert works == api_store.WORKS
        assert manifest_csv == api_store.MANIFEST_CSV
        assert ratings_log == api_store.RATINGS_LOG

        full_response = client.get(f"/works/{work_id}/full")
        assert full_response.status_code == 200
        assert full_response.content == b"fake-master"
        assert art_root == api_main.ART_WORKS_ROOT
        assert image_cache == api_main.IMAGE_CACHE_DIR
    finally:
        monkeypatch.undo()
        _reload_api_modules()


def test_env_path_anchors_relative_overrides(monkeypatch) -> None:
    monkeypatch.setenv("FAA_STAGING_DIR", "tmp/sidecars")

    assert (
        env_path("FAA_STAGING_DIR", REPO_ROOT / "staging_sidecars")
        == REPO_ROOT / "tmp" / "sidecars"
    )


class TestOneSidecarTree:
    """The DEFAULT tree the store reads, which no other test in this file pins.

    Every other test here sets `FAA_STAGING_DIR` explicitly, so none of them ever
    exercises the default — and the default is exactly what broke. The archive
    kept sidecars in two trees, `staging_sidecars/` and `Art/works/`, with the
    second declared canonical and the first the one this store actually read.
    They drifted; because the audit checks read staging too, they all reported
    clean while the canonical tree held real defects, including an artist
    misattribution that put Rembrandt van Rijn on a Rembrandt *Peale* portrait.

    The workspace collapsed the two onto `Art/works` (its DECISIONS.md D020,
    2026-08-10) and quarantined the other. Verified by deliberate break: with the
    old default restored, every other test in this file still passed and only
    these fail.
    """

    def test_default_is_the_canonical_works_tree(self, monkeypatch) -> None:
        monkeypatch.delenv("FAA_WORKS_DIR", raising=False)
        monkeypatch.delenv("FAA_STAGING_DIR", raising=False)
        try:
            _, api_store = _reload_api_modules()
            assert DEFAULT_ART_WORKS_ROOT == api_store.WORKS, (
                "the store must default to the canonical archive; a default of "
                "staging_sidecars/ is the retired tree and no longer exists"
            )
            assert "staging_sidecars" not in str(api_store.WORKS)
        finally:
            monkeypatch.undo()
            _reload_api_modules()

    def test_works_dir_env_wins_over_the_retired_name(self, tmp_path, monkeypatch) -> None:
        """`FAA_STAGING_DIR` is honoured only as a fallback, never over the new name."""
        chosen = tmp_path / "chosen"
        monkeypatch.setenv("FAA_WORKS_DIR", str(chosen))
        monkeypatch.setenv("FAA_STAGING_DIR", str(tmp_path / "retired"))
        try:
            _, api_store = _reload_api_modules()
            assert chosen == api_store.WORKS
        finally:
            monkeypatch.undo()
            _reload_api_modules()


_WORKSPACE_WORKS = (
    "aaaa0001-workspace-work-one",
    "bbbb0002-workspace-work-two",
    "cccc0003-workspace-work-three",
    "dddd0004-workspace-work-four",
)


def _seed_home_works(home: Path) -> Path:
    works_dir = home / "Library" / "CloudStorage" / "Dropbox" / "Pictures" / "Art" / "works"
    works_dir.mkdir(parents=True, exist_ok=True)
    for wid in _WORKSPACE_WORKS:
        work_dir = works_dir / wid
        work_dir.mkdir(exist_ok=True)
        (work_dir / "meta.json").write_text(
            json.dumps(
                {
                    "work_id": wid,
                    "schema_version": "1.0",
                    "artist": {"name": "Workspace Artist"},
                    "title": wid.split("-", 1)[1],
                    "files": {
                        "master": {
                            "filename": "master.jpg",
                            "sha256": "a" * 64,
                            "size_bytes": 1234,
                            "ingested_at": "2026-08-09T00:00:00+00:00",
                        }
                    },
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
    return works_dir


def _run_fresh_python(code: str, *, env_overrides: dict[str, str]) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FAA_")}
    src_path = str(REPO_ROOT / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_path}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else src_path
    )
    env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert (
        proc.returncode == 0
    ), f"subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    loaded = json.loads(proc.stdout)
    assert isinstance(loaded, dict)
    return loaded


def test_workspace_only_resolves_histories_for_companion_and_scripts(tmp_path: Path) -> None:
    """With only FAA_WORKSPACE set, companion, scripts, /healthz, and comparisons align."""
    home = tmp_path / "home"
    _seed_home_works(home)
    workspace = tmp_path / "workspace"
    data_dir = workspace / "data"
    data_dir.mkdir(parents=True)

    a, b, c, d = _WORKSPACE_WORKS
    ratings_path = data_dir / "ratings_log.jsonl"
    ratings_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {"work_id": a, "quality": 9, "fit": 9, "ts": "2026-08-10T00:00:00+00:00"}
                ),
                json.dumps(
                    {"work_id": b, "quality": 7, "fit": 8, "ts": "2026-08-10T00:01:00+00:00"}
                ),
                json.dumps(
                    {"work_id": c, "quality": 6, "fit": 7, "ts": "2026-08-10T00:02:00+00:00"}
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    comparisons_path = data_dir / "pairwise_comparisons.jsonl"
    comparisons_path.write_text(
        "\n".join(
            [
                json.dumps({"ts": "2026-08-10T00:00:00+00:00", "winner": a, "loser": b}),
                json.dumps({"ts": "2026-08-10T00:01:00+00:00", "winner": a, "loser": c}),
                json.dumps({"ts": "2026-08-10T00:02:00+00:00", "winner": a, "loser": d}),
                json.dumps({"ts": "2026-08-10T00:03:00+00:00", "winner": b, "loser": c}),
                json.dumps(
                    {
                        "ts": "2026-08-10T00:04:00+00:00",
                        "winner": "zzzz9999-out-of-scope",
                        "loser": a,
                    }
                ),
                "not-valid-json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    qs = "&".join(f"work_id={wid}" for wid in _WORKSPACE_WORKS)
    script = f"""
import json, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd() / "scripts"))
import make_eink_card
import propose_subject_tags
from fine_art_archive.api import main, store

client = TestClient(main.app)
healthz = client.get("/healthz").json()
next_pair = client.get("/preference/comparisons/next?{qs}").json()
summary = client.get("/preference/comparisons/summary?{qs}").json()
print(json.dumps({{
    "store_ratings": str(store.RATINGS_LOG),
    "main_comparisons": str(main.PREFERENCE_COMPARISONS),
    "eink_ratings": str(make_eink_card.RATINGS),
    "tagger_ratings": str(propose_subject_tags.RATINGS_LOG),
    "tagger_root": str(propose_subject_tags.ROOT),
    "healthz": healthz,
    "next": next_pair,
    "summary": summary,
}}))
"""
    payload = _run_fresh_python(
        script,
        env_overrides={"HOME": str(home), "FAA_WORKSPACE": str(workspace)},
    )

    assert payload["store_ratings"] == str(ratings_path)
    assert payload["main_comparisons"] == str(comparisons_path)
    assert payload["eink_ratings"] == str(ratings_path)
    assert payload["tagger_ratings"] == str(ratings_path)
    assert payload["tagger_root"] == str(workspace)

    healthz = payload["healthz"]
    assert healthz["ratings_log_path"] == str(ratings_path)
    assert healthz["ratings_log_exists"] is True
    assert healthz["preference_comparisons_path"] == str(comparisons_path)
    assert healthz["preference_comparisons_exists"] is True
    assert healthz["ratings_count"] == 3
    sources = {item["name"]: item for item in healthz["history_sources"]}
    assert sources["ratings_log"]["path"] == str(ratings_path)
    assert sources["ratings_log"]["exists"] is True
    assert sources["ratings_log"]["records"] == 3
    assert sources["preference_comparisons"]["path"] == str(comparisons_path)
    assert sources["preference_comparisons"]["exists"] is True
    assert sources["preference_comparisons"]["records"] == 6

    assert payload["next"]["comparisons_done"] == 4
    assert payload["summary"]["comparable"] is True
    assert payload["summary"]["ranking"][0]["work_id"] == a


def test_explicit_overrides_win_and_leave_workspace_files_byte_identical(tmp_path: Path) -> None:
    """Explicit FAA_RATINGS_LOG / FAA_PREFERENCE_COMPARISONS win and never mutate workspace files."""
    home = tmp_path / "home"
    _seed_home_works(home)
    workspace = tmp_path / "workspace"
    ws_data = workspace / "data"
    ws_data.mkdir(parents=True)

    a, b, c, _d = _WORKSPACE_WORKS
    ws_ratings = ws_data / "ratings_log.jsonl"
    ws_comparisons = ws_data / "pairwise_comparisons.jsonl"
    ws_ratings.write_text(
        json.dumps({"work_id": a, "quality": 4, "fit": 4, "ts": "2026-08-10T00:00:00+00:00"})
        + "\n",
        encoding="utf-8",
    )
    ws_comparisons.write_text(
        json.dumps({"ts": "2026-08-10T00:00:00+00:00", "winner": b, "loser": a}) + "\n",
        encoding="utf-8",
    )
    ws_ratings_before = ws_ratings.read_bytes()
    ws_comparisons_before = ws_comparisons.read_bytes()

    override_dir = tmp_path / "overrides"
    override_dir.mkdir()
    ov_ratings = override_dir / "custom_ratings.jsonl"
    ov_comparisons = override_dir / "custom_comparisons.jsonl"
    ov_ratings.write_text(
        json.dumps({"work_id": c, "quality": 8, "fit": 8, "ts": "2026-08-10T01:00:00+00:00"})
        + "\n",
        encoding="utf-8",
    )
    ov_comparisons.write_text(
        json.dumps({"ts": "2026-08-10T01:00:00+00:00", "winner": a, "loser": b}) + "\n",
        encoding="utf-8",
    )

    script = f"""
import json, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd() / "scripts"))
import make_eink_card
import propose_subject_tags
from fine_art_archive.api import main, store

client = TestClient(main.app)
r_rate = client.post("/works/{a}/rate", json={{"quality": 9, "fit": 9}})
r_pick = client.post("/preference/comparisons", json={{"winner": "{a}", "loser": "{c}"}})
healthz = client.get("/healthz").json()
summary = client.get("/preference/comparisons/summary?work_id={a}&work_id={b}&work_id={c}").json()
print(json.dumps({{
    "rate_status": r_rate.status_code,
    "pick_status": r_pick.status_code,
    "store_ratings": str(store.RATINGS_LOG),
    "main_comparisons": str(main.PREFERENCE_COMPARISONS),
    "eink_ratings": str(make_eink_card.RATINGS),
    "tagger_ratings": str(propose_subject_tags.RATINGS_LOG),
    "healthz": healthz,
    "summary": summary,
}}))
"""
    payload = _run_fresh_python(
        script,
        env_overrides={
            "HOME": str(home),
            "FAA_WORKSPACE": str(workspace),
            "FAA_RATINGS_LOG": str(ov_ratings),
            "FAA_PREFERENCE_COMPARISONS": str(ov_comparisons),
        },
    )

    assert payload["rate_status"] == 200
    assert payload["pick_status"] == 200
    assert payload["store_ratings"] == str(ov_ratings)
    assert payload["main_comparisons"] == str(ov_comparisons)
    assert payload["eink_ratings"] == str(ov_ratings)
    assert payload["tagger_ratings"] == str(ov_ratings)
    assert payload["healthz"]["ratings_log_path"] == str(ov_ratings)
    assert payload["healthz"]["preference_comparisons_path"] == str(ov_comparisons)
    assert payload["healthz"]["ratings_count"] == 2
    assert payload["summary"]["ranking"][0]["work_id"] == a
    assert len(ov_ratings.read_text(encoding="utf-8").splitlines()) == 2
    assert len(ov_comparisons.read_text(encoding="utf-8").splitlines()) == 2
    assert ws_ratings.read_bytes() == ws_ratings_before
    assert ws_comparisons.read_bytes() == ws_comparisons_before


def test_fresh_install_and_appended_histories_survive_restart(tmp_path: Path) -> None:
    """Missing files work on a fresh install and API appends survive a fresh-process restart."""
    home = tmp_path / "home"
    _seed_home_works(home)
    workspace = tmp_path / "empty-workspace"
    workspace.mkdir()

    a, b, c, d = _WORKSPACE_WORKS
    qs = "&".join(f"work_id={wid}" for wid in _WORKSPACE_WORKS)

    first_run = f"""
import json
from fastapi.testclient import TestClient
from fine_art_archive.api import main

client = TestClient(main.app)
before_health = client.get("/healthz").json()
before_next = client.get("/preference/comparisons/next?{qs}").json()
before_summary = client.get("/preference/comparisons/summary?{qs}").json()

assert client.post("/works/{a}/rate", json={{"quality": 10, "fit": 9}}).status_code == 200
assert client.post("/works/{b}/rate", json={{"quality": 7, "fit": 7}}).status_code == 200
for w, l in (("{a}", "{b}"), ("{b}", "{c}"), ("{c}", "{d}")):
    assert client.post("/preference/comparisons", json={{"winner": w, "loser": l}}).status_code == 200

after_health = client.get("/healthz").json()
print(json.dumps({{
    "before_health": before_health,
    "before_next": before_next,
    "before_summary": before_summary,
    "after_health": after_health,
}}))
"""
    p1 = _run_fresh_python(
        first_run,
        env_overrides={"HOME": str(home), "FAA_WORKSPACE": str(workspace)},
    )
    expected_ratings = workspace / "data" / "ratings_log.jsonl"
    expected_comparisons = workspace / "data" / "pairwise_comparisons.jsonl"

    assert p1["before_health"]["ratings_log_path"] == str(expected_ratings)
    assert p1["before_health"]["ratings_log_exists"] is False
    assert p1["before_health"]["preference_comparisons_path"] == str(expected_comparisons)
    assert p1["before_health"]["preference_comparisons_exists"] is False
    assert p1["before_health"]["ratings_count"] == 0
    assert p1["before_next"]["comparisons_done"] == 0
    assert p1["before_next"]["pair"] is not None
    assert p1["before_summary"]["comparable"] is False

    assert p1["after_health"]["ratings_log_exists"] is True
    assert p1["after_health"]["preference_comparisons_exists"] is True
    assert p1["after_health"]["ratings_count"] == 2
    assert expected_ratings.is_file()
    assert expected_comparisons.is_file()

    restart_run = f"""
import json
from fastapi.testclient import TestClient
from fine_art_archive.api import main

client = TestClient(main.app)
print(json.dumps({{
    "healthz": client.get("/healthz").json(),
    "ratings_a": client.get("/works/{a}/ratings").json(),
    "next": client.get("/preference/comparisons/next?{qs}").json(),
    "summary": client.get("/preference/comparisons/summary?{qs}").json(),
}}))
"""
    p2 = _run_fresh_python(
        restart_run,
        env_overrides={"HOME": str(home), "FAA_WORKSPACE": str(workspace)},
    )
    assert p2["healthz"]["ratings_log_path"] == str(expected_ratings)
    assert p2["healthz"]["ratings_log_exists"] is True
    assert p2["healthz"]["preference_comparisons_path"] == str(expected_comparisons)
    assert p2["healthz"]["preference_comparisons_exists"] is True
    assert p2["healthz"]["ratings_count"] == 2
    assert len(p2["ratings_a"]["ratings"]) == 1
    assert p2["next"]["comparisons_done"] == 3
    assert p2["summary"]["comparable"] is True
    assert [row["work_id"] for row in p2["summary"]["ranking"]] == [a, b, c, d]


def test_unset_workspace_resolves_under_temporary_home_default_workspace(tmp_path: Path) -> None:
    """With FAA_WORKSPACE unset and a temporary HOME, both logs resolve under DEFAULT_WORKSPACE."""
    home = tmp_path / "temp-home"
    home.mkdir()
    expected_ws = home / "Library" / "CloudStorage" / "Dropbox" / "Pictures" / "Claude Project"
    expected_ratings = expected_ws / "data" / "ratings_log.jsonl"
    expected_comparisons = expected_ws / "data" / "pairwise_comparisons.jsonl"

    script = """
import json, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd() / "scripts"))
import make_eink_card
import propose_subject_tags
from fine_art_archive.api import config, gates, main, store

healthz = TestClient(main.app).get("/healthz").json()
print(json.dumps({
    "config_default_workspace": str(config.DEFAULT_WORKSPACE),
    "gates_default_workspace": str(gates.DEFAULT_WORKSPACE),
    "store_ratings": str(store.RATINGS_LOG),
    "main_comparisons": str(main.PREFERENCE_COMPARISONS),
    "eink_ratings": str(make_eink_card.RATINGS),
    "tagger_ratings": str(propose_subject_tags.RATINGS_LOG),
    "tagger_root": str(propose_subject_tags.ROOT),
    "healthz": healthz,
}))
"""
    payload = _run_fresh_python(script, env_overrides={"HOME": str(home)})

    assert payload["config_default_workspace"] == str(expected_ws)
    assert payload["gates_default_workspace"] == str(expected_ws)
    assert payload["store_ratings"] == str(expected_ratings)
    assert payload["main_comparisons"] == str(expected_comparisons)
    assert payload["eink_ratings"] == str(expected_ratings)
    assert payload["tagger_ratings"] == str(expected_ratings)
    assert payload["tagger_root"] == str(expected_ws)
    assert payload["healthz"]["ratings_log_path"] == str(expected_ratings)
    assert payload["healthz"]["ratings_log_exists"] is False
    assert payload["healthz"]["preference_comparisons_path"] == str(expected_comparisons)
    assert payload["healthz"]["preference_comparisons_exists"] is False


def test_competing_checkout_and_workspace_histories_surface_conflict_in_fresh_process(
    tmp_path: Path,
) -> None:
    """When checkout preference_comparisons.jsonl and workspace history coexist, workspace wins."""
    home = tmp_path / "home"
    _seed_home_works(home)
    workspace = tmp_path / "workspace"
    ws_data = workspace / "data"
    ws_data.mkdir(parents=True)

    a, b, c, d = _WORKSPACE_WORKS
    ws_comparisons = ws_data / "pairwise_comparisons.jsonl"
    ws_comparisons.write_text(
        "\n".join(
            [
                json.dumps({"ts": "2026-08-10T00:00:00+00:00", "winner": a, "loser": b}),
                json.dumps({"ts": "2026-08-10T00:01:00+00:00", "winner": b, "loser": c}),
                json.dumps({"ts": "2026-08-10T00:02:00+00:00", "winner": c, "loser": d}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    legacy_checkout = tmp_path / "checkout_data" / "preference_comparisons.jsonl"
    legacy_checkout.parent.mkdir(parents=True)
    legacy_checkout.write_text(
        "\n".join(
            [
                json.dumps({"ts": "2026-08-09T00:00:00+00:00", "winner": a, "loser": b}),
                json.dumps({"ts": "2026-08-09T00:01:00+00:00", "winner": d, "loser": a}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    legacy_bytes_before = legacy_checkout.read_bytes()

    qs = "&".join(f"work_id={wid}" for wid in _WORKSPACE_WORKS)
    script = f"""
import json
from pathlib import Path
from fastapi.testclient import TestClient
from fine_art_archive.api import config, main

default_legacy = str(main.LEGACY_PREFERENCE_COMPARISONS)
expected_default_legacy = str(config.REPO_ROOT / "data" / "preference_comparisons.jsonl")
main.LEGACY_PREFERENCE_COMPARISONS = Path({str(legacy_checkout)!r})

client = TestClient(main.app)
healthz = client.get("/healthz").json()
next_pair = client.get("/preference/comparisons/next?{qs}").json()
summary = client.get("/preference/comparisons/summary?{qs}").json()
post_resp = client.post("/preference/comparisons", json={{"winner": "{a}", "loser": "{d}"}})
print(json.dumps({{
    "default_legacy": default_legacy,
    "expected_default_legacy": expected_default_legacy,
    "healthz": healthz,
    "next": next_pair,
    "summary": summary,
    "post_status": post_resp.status_code,
}}))
"""
    payload = _run_fresh_python(
        script,
        env_overrides={"HOME": str(home), "FAA_WORKSPACE": str(workspace)},
    )

    assert payload["default_legacy"] == payload["expected_default_legacy"]
    assert payload["post_status"] == 200
    assert payload["next"]["comparisons_done"] == 3
    assert [row["work_id"] for row in payload["summary"]["ranking"]] == [a, b, c, d]
    assert payload["summary"]["comparable"] is True

    conflict = payload["next"]["conflict"]
    assert conflict is not None
    assert conflict["kind"] == "coexisting_checkout_history"
    assert conflict["winner"] == "active"
    assert conflict["active_path"] == str(ws_comparisons)
    assert conflict["competing_path"] == str(legacy_checkout)
    assert conflict["active_records"] == 3
    assert conflict["competing_records"] == 2
    assert payload["summary"]["conflict"] == conflict
    assert any(str(legacy_checkout) in note for note in payload["summary"]["notes"])
    assert len(payload["healthz"]["history_conflicts"]) == 1
    assert payload["healthz"]["history_conflicts"][0] == conflict

    # Appends went to workspace only; competing checkout file stays untouched on disk.
    assert len(ws_comparisons.read_text(encoding="utf-8").splitlines()) == 4
    assert legacy_checkout.read_bytes() == legacy_bytes_before
