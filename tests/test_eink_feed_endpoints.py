"""The e-ink feed: what a dumb panel gets when it polls, and what it must never get.

The device on the other end of these URLs has no memory, no screen to show an error on, and no way
to tell a 404 from a blank wall. So the failure that matters here is not an exception — it is a
frame that goes dark and stays dark until somebody walks past and notices.

Two properties carry most of that weight, and both are stated in the code's own docstrings:

* *"A feed must only advertise works it can actually serve, or a device polling `next` walks into a
  404 and shows nothing."* — a playlist may resolve to works whose master file is absent, and those
  must be filtered out of the list rather than discovered at render time.
* *"Which work this returns is computed from the clock, not from server state, so it is idempotent,
  survives a reboot at either end, and two frames on the same feed stay in step."* — the rotation
  index is a pure function of the wall clock, which is what makes a stateless device correct.

Neither was tested.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from fine_art_archive import eink as _eink
from fine_art_archive.api import main as api_main
from fine_art_archive.api import store as api_store
from fine_art_archive.api.main import app
from fine_art_archive.eink.feed import rotation_index
from fine_art_archive.eink.palette import PALETTES, Palette
from fine_art_archive.eink.targets import TARGETS, RenderTarget


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A works tree, a playlist store, and a tile cache, none of them the real ones."""
    works = tmp_path / "works"
    works.mkdir()
    monkeypatch.setattr(api_store, "WORKS", works)
    monkeypatch.setattr(api_main, "ART_WORKS_ROOT", works)
    monkeypatch.setattr(api_main, "IMAGE_CACHE_DIR", tmp_path / "image_cache")
    monkeypatch.setattr(api_main, "EINK_PLAYLISTS", tmp_path / "eink_playlists.json")
    monkeypatch.setattr(
        api_main, "_playlists", _eink.PlaylistStore(tmp_path / "eink_playlists.json")
    )
    monkeypatch.setattr(api_main, "_sidecars_cache", None)
    return works


def _work(archive: Path, work_id: str, *, title: str, master: bool = True) -> None:
    """One work: a sidecar always, a master image only when asked for."""
    directory = archive / work_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "work_id": work_id,
                "title": title,
                "artist": {"name": "A Painter"},
                "year": "1650",
                "subject": {},
            }
        ),
        encoding="utf-8",
    )
    if master:
        Image.new("RGB", (80, 60), (30, 60, 90)).save(directory / "master.jpeg", "JPEG")
    api_main._sidecars_cache = None


def _save(client: TestClient, **body) -> dict:
    payload = {"name": "Wall", "spec": {}, "interval": "daily"}
    payload.update(body)
    response = client.post("/eink/playlists", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_feed_etag_tracks_ordered_palette_and_measurement_only(monkeypatch):
    palette = Palette("feed-validator", ((0, 0, 0), (255, 255, 255)))
    target = RenderTarget("palette-validator", "Palette validator", 8, 6, palette.name)
    monkeypatch.setitem(TARGETS, target.key, target)
    monkeypatch.setitem(PALETTES, palette.name, palette)

    colour_changed = replace(palette, colours=((1, 2, 3), (255, 255, 255)))
    order_changed = replace(palette, colours=tuple(reversed(palette.colours)))
    measured_changed = replace(palette, measured=True)
    provenance_only = replace(palette, name="alias", note="provenance only")

    # Fingerprint is ordered colours + measured only; provenance fields are ignored.
    base_fp = _eink.palette_fingerprint(palette)
    assert base_fp == "[[[0,0,0],[255,255,255]],false]"
    assert _eink.palette_fingerprint(replace(palette)) == base_fp
    assert _eink.palette_fingerprint(provenance_only) == base_fp
    colour_fp = _eink.palette_fingerprint(colour_changed)
    order_fp = _eink.palette_fingerprint(order_changed)
    measured_fp = _eink.palette_fingerprint(measured_changed)
    assert colour_fp != base_fp
    assert order_fp != base_fp
    assert measured_fp != base_fp
    # Colour and measured are separate obligations: each mutates a different part.
    assert colour_fp != measured_fp
    assert colour_fp == "[[[1,2,3],[255,255,255]],false]"
    assert measured_fp == "[[[0,0,0],[255,255,255]],true]"

    def tag(value):
        return _eink.item_etag("work", target.key, "none", 123, fit="contain", palette=value)

    def tag_identity(value):
        # Feed routes pass the fingerprint through item_etag before conditionals.
        return _eink.item_etag(
            "work",
            target.key,
            "none",
            123,
            fit="contain",
            palette_identity=_eink.palette_fingerprint(value),
        )

    original = tag(palette)
    assert tag_identity(palette) == original
    # Unchanged palette (and provenance-only edits) keep a stable validator.
    assert tag(replace(palette)) == original
    assert tag(provenance_only) == original
    # Colour-changing mutations invalidate; measured-only is a distinct invalidation.
    colour_tag = tag(colour_changed)
    order_tag = tag(order_changed)
    measured_tag = tag(measured_changed)
    assert colour_tag != original
    assert order_tag != original
    assert measured_tag != original
    assert colour_tag != measured_tag
    assert tag_identity(colour_changed) == colour_tag != original
    assert tag_identity(measured_changed) == measured_tag != original
    # Master mtime, fit and strategy stay in the validator alongside the fingerprint.
    assert (
        _eink.item_etag(
            "work",
            target.key,
            "none",
            123,
            fit="contain",
            render_strategy="color",
            palette=palette,
        )
        == original
    )
    assert (
        _eink.item_etag(
            "work",
            target.key,
            "none",
            124,
            fit="contain",
            render_strategy="color",
            palette=palette,
        )
        != original
    )
    # The default path must also observe palette changes for existing callers.
    assert _eink.item_etag("work", target.key, "none", 123, fit="contain") == original
    monkeypatch.setitem(PALETTES, palette.name, measured_changed)
    assert _eink.item_etag("work", target.key, "none", 123, fit="contain") != original


@pytest.mark.parametrize("route", ["image/0", "current"])
@pytest.mark.parametrize("change", ["colours", "measured"])
def test_palette_change_revalidates_feed_image(client, archive, monkeypatch, route, change):
    work_id = "aaa1111-palette-cache"
    _work(archive, work_id, title="Palette cache")
    palette = Palette("feed-cache", ((0, 0, 0), (255, 255, 255), (255, 0, 0)))
    target = RenderTarget("palette-cache", "Palette cache", 8, 6, palette.name)
    monkeypatch.setitem(PALETTES, palette.name, palette)
    monkeypatch.setitem(TARGETS, target.key, target)
    saved = _save(client, target=target.key, dither="none", fit="contain")
    url = f"/feed/{saved['id']}/{route}"
    master_mtime = (archive / work_id / "master.jpeg").stat().st_mtime
    original = client.get(url)
    assert original.status_code == 200
    old_tag = original.headers["ETag"]
    assert original.headers["X-Palette-Measured"] == "False"
    unchanged = client.get(url)
    assert unchanged.headers["ETag"] == old_tag
    assert unchanged.content == original.content
    assert client.get(url, headers={"If-None-Match": old_tag}).status_code == 304

    updated_palette = (
        replace(palette, colours=((10, 20, 30), (220, 230, 240), (100, 150, 200)))
        if change == "colours"
        else replace(palette, measured=True)
    )
    monkeypatch.setitem(PALETTES, palette.name, updated_palette)
    refreshed = client.get(url, headers={"If-None-Match": old_tag})
    assert refreshed.status_code == 200, "palette changes must invalidate the old validator"
    assert refreshed.headers["ETag"] != old_tag
    assert refreshed.headers["X-Palette-Measured"] == str(updated_palette.measured)
    assert refreshed.headers["X-Render-Strategy"] == original.headers["X-Render-Strategy"]
    assert refreshed.headers["Cache-Control"] == original.headers["Cache-Control"]
    assert (archive / work_id / "master.jpeg").stat().st_mtime == master_mtime
    with (
        Image.open(BytesIO(original.content)) as before,
        Image.open(BytesIO(refreshed.content)) as after,
    ):
        before_pixels = list(before.convert("RGB").getdata())
        after_pixels = list(after.convert("RGB").getdata())
    if change == "colours":
        assert after_pixels != before_pixels
        assert set(after_pixels) <= set(updated_palette.colours)
    else:
        assert after_pixels == before_pixels
    current = client.get(url, headers={"If-None-Match": refreshed.headers["ETag"]})
    assert current.status_code == 304
    assert current.content == b""


@pytest.mark.parametrize("route", ["image/0", "current"])
@pytest.mark.parametrize(
    "before,after", [("contain", "cover"), ("cover", "stretch"), ("stretch", "contain")]
)
def test_fit_change_invalidates_saved_feed_image(
    client, archive, monkeypatch, route, before, after
):
    work_id = "aaa1111-fit-cache"
    _work(archive, work_id, title="Fit cache")
    # Unequal geometry and patterned pixels distinguish all three actual renderings.
    master = Image.new("RGB", (10, 30), "white")
    for y in range(30):
        for x in range(10):
            master.putpixel((x, y), (0, 0, 0) if x < 4 and 5 <= y < 25 else (255, 255, 255))
    master.save(archive / work_id / "master.jpeg", "JPEG")
    target = RenderTarget("fit-cache", "Fit cache", 30, 20, "spectra6")
    monkeypatch.setitem(TARGETS, target.key, target)
    saved = _save(client, target=target.key, dither="none", fit=before)
    url = f"/feed/{saved['id']}/{route}"
    original = client.get(url)
    assert original.status_code == 200
    old_tag = original.headers["ETag"]
    assert client.get(url, headers={"If-None-Match": old_tag}).status_code == 304

    updated = _save(client, id=saved["id"], target=target.key, dither="none", fit=after)
    assert updated["id"] == saved["id"]
    unconditional = client.get(url)
    assert unconditional.status_code == 200
    assert unconditional.content != original.content
    with Image.open(BytesIO(unconditional.content)) as rendered:
        assert rendered.size == target.size
    revalidated = client.get(url, headers={"If-None-Match": old_tag})
    assert revalidated.status_code == 200, "changed framing must invalidate the old image"
    assert revalidated.content == unconditional.content
    assert revalidated.headers["ETag"] != old_tag
    assert revalidated.headers["Cache-Control"] == original.headers["Cache-Control"]
    current = client.get(url, headers={"If-None-Match": revalidated.headers["ETag"]})
    assert current.status_code == 304
    assert current.content == b""


@pytest.mark.parametrize("route", ["image/0", "current"])
@pytest.mark.parametrize("default_fit", ["contain", "cover", "stretch"])
@pytest.mark.parametrize("unset_fit", [None, ""])
def test_unset_fit_and_explicit_target_default_share_feed_etag(
    client, archive, monkeypatch, route, default_fit, unset_fit
):
    _work(archive, "aaa1111-fit-default", title="Default fit")
    target = RenderTarget("fit-default", "Fit default", 30, 20, "spectra6", fit=default_fit)
    monkeypatch.setitem(TARGETS, target.key, target)
    saved = _save(client, target=target.key, dither="none", fit=unset_fit)
    url = f"/feed/{saved['id']}/{route}"
    original = client.get(url)
    assert original.status_code == 200
    _save(client, id=saved["id"], target=target.key, dither="none", fit=default_fit)
    explicit = client.get(url)
    assert explicit.status_code == 200
    assert explicit.content == original.content
    assert explicit.headers["ETag"] == original.headers["ETag"]
    assert client.get(url, headers={"If-None-Match": original.headers["ETag"]}).status_code == 304


def test_applied_strategy_change_invalidates_etag(client, archive, monkeypatch):
    """The issue's named feed gate rejects a validator for the former policy."""
    import io

    from fine_art_archive.eink import render_strategy

    _work(archive, "magenta", title="Magenta")
    Image.new("RGB", (40, 20), (255, 0, 255)).save(
        archive / "magenta" / "master.jpeg", format="PNG"
    )
    target = _eink.RenderTarget("strategy-test", "Test", 40, 20, "spectra6")
    monkeypatch.setitem(_eink.TARGETS, target.key, target)
    playlist = _save(client, target=target.key, dither="none")
    url = f"/feed/{playlist['id']}/current"
    first = client.get(url)
    assert first.status_code == 200
    assert first.headers["X-Render-Strategy"] == "grayscale"
    monkeypatch.setitem(render_strategy._DEFAULT_POLICY, "poorly-served", "color")
    changed = client.get(url, headers={"If-None-Match": first.headers["ETag"]})
    assert changed.status_code == 200
    assert changed.headers["X-Render-Strategy"] == "color"
    assert changed.headers["ETag"] != first.headers["ETag"]
    assert changed.content != first.content
    with Image.open(io.BytesIO(changed.content)) as rendered:
        assert set(rendered.getdata()) - {target.palette.black, target.palette.white}


def test_atomic_sidecar_writer_forces_utf8_under_ascii_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ASCII process locale must not prevent sidecars from preserving artist names."""
    real_fdopen = api_main.os.fdopen
    encodings: list[str | None] = []

    def ascii_default_fdopen(fd: int, mode: str = "r", *args, **kwargs):
        encoding = kwargs.get("encoding")
        encodings.append(encoding)
        if "b" not in mode and encoding in (None, "locale"):
            kwargs["encoding"] = "ascii"
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(api_main.os, "fdopen", ascii_default_fdopen)
    sidecar = tmp_path / "meta.json"

    api_main._write_sidecar_atomic(sidecar, {"artist": {"name": "Albrecht Dürer"}})

    assert encodings == ["utf-8"]
    assert json.loads(sidecar.read_bytes().decode("utf-8"))["artist"]["name"] == "Albrecht Dürer"


def test_subject_tag_event_writer_forces_utf8_under_ascii_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Subject-tag audit events use the same explicit encoding guarantee as sidecars."""
    events = tmp_path / "subject_tag_events.jsonl"
    real_open = open
    encodings: list[str | None] = []

    def ascii_default_open(file, mode: str = "r", *args, **kwargs):
        encoding = kwargs.get("encoding")
        if Path(file) == events:
            encodings.append(encoding)
            if "b" not in mode and encoding in (None, "locale"):
                kwargs["encoding"] = "ascii"
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(api_main, "SUBJECT_TAG_EVENTS", events)
    monkeypatch.setattr(api_main, "open", ascii_default_open, raising=False)

    api_main._append_subject_tag_event({"reviewer": "Björk", "tag": "café"})

    assert encodings == ["utf-8"]
    assert json.loads(events.read_bytes().decode("utf-8"))["reviewer"] == "Björk"


# ---------------------------------------------------------------------------------------------
# A feed only advertises what it can serve.
# ---------------------------------------------------------------------------------------------


def test_a_work_with_no_master_is_left_out_of_the_feed(client, archive):
    """The property the code names: a device polling `next` must never be handed a work whose
    image is missing, because it walks straight into a 404 and shows nothing."""
    _work(archive, "aaa1111-with-a-master", title="Served", master=True)
    _work(archive, "bbb2222-without-master", title="Sidecar only", master=False)
    playlist = _save(client)

    listed = client.get("/eink/playlists").json()["playlists"][0]
    nxt = client.get(f"/feed/{playlist['id']}/next").json()

    assert listed["resolved_count"] == 1
    assert nxt["count"] == 1
    assert nxt["work_id"] == "aaa1111-with-a-master"


def test_a_playlist_that_resolves_to_nothing_says_so_rather_than_erroring(client, archive):
    """Every one of its works has lost its master. That is a real state — an archive mid-move —
    and it has to read as an empty feed, not a crash."""
    _work(archive, "bbb2222-without-master", title="Sidecar only", master=False)
    playlist = _save(client)

    for path in ("current", "next", "image/0"):
        response = client.get(f"/feed/{playlist['id']}/{path}")
        assert response.status_code == 404, path
        assert "no works with local images" in response.json()["detail"]


def test_the_listing_reports_a_resolve_failure_without_failing_the_whole_list(client, archive):
    """One malformed saved playlist must not take out the page that would let you fix it."""
    _work(archive, "aaa1111-with-a-master", title="Served")
    good = _save(client, name="Good")
    bad = _save(client, name="Bad")
    store = api_main._playlists
    broken = store.get(bad["id"])
    broken.spec = {"sort": "no-such-sort-order"}
    store.save(broken)

    rows = {row["id"]: row for row in client.get("/eink/playlists").json()["playlists"]}

    assert rows[good["id"]]["resolved_count"] == 1
    assert rows[bad["id"]]["resolved_count"] is None
    assert "error" in rows[bad["id"]]


def test_the_listing_scans_the_corpus_once_for_every_playlist(client, archive, monkeypatch):
    """`_all_sidecars()` walks the whole works tree. Doing it per saved playlist turns a page
    render into N corpus scans over a Dropbox-mounted archive."""
    _work(archive, "aaa1111-with-a-master", title="Served")
    for index in range(4):
        _save(client, name=f"Wall {index}")

    scans = {"count": 0}
    real = api_main._all_sidecars

    def counted():
        scans["count"] += 1
        return real()

    monkeypatch.setattr(api_main, "_all_sidecars", counted)
    assert client.get("/eink/playlists").status_code == 200

    assert scans["count"] == 1


# ---------------------------------------------------------------------------------------------
# The clock decides, not the server.
# ---------------------------------------------------------------------------------------------


def test_the_same_instant_gives_the_same_index():
    """Idempotence is what lets a panel poll the same URL forever without flickering between
    works on every request."""
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
    first = rotation_index(7, "daily", now=now)
    second = rotation_index(7, "daily", now=now)

    assert first == second


def test_two_devices_on_the_same_feed_agree():
    """No shared state, no handshake — only the clock. Two frames in the same room show the same
    work because they compute the same number, not because they talked."""
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)

    assert rotation_index(5, "hourly", now=now) == rotation_index(5, "hourly", now=now)


def test_an_offset_shifts_a_second_frame_to_a_different_work():
    """A pair of frames on one wall showing the same painting is the reason `offset` exists."""
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)

    assert rotation_index(5, "daily", now=now, offset=1) != rotation_index(5, "daily", now=now)


def test_the_index_advances_once_per_interval():
    """A minute later is the same work; an interval later is the next one. Getting this wrong
    either freezes the frame or exhausts an e-ink panel's refresh budget."""
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)

    assert rotation_index(9, "hourly", now=now + timedelta(minutes=1)) == rotation_index(
        9, "hourly", now=now
    )
    assert rotation_index(9, "hourly", now=now + timedelta(hours=1)) != rotation_index(
        9, "hourly", now=now
    )


@pytest.mark.parametrize("interval", sorted(_eink.INTERVALS))
def test_every_declared_interval_advances_after_its_own_period(interval):
    seconds = _eink.INTERVALS[interval]
    now = datetime(2026, 8, 31, 0, 0, tzinfo=UTC)

    before = rotation_index(11, interval, now=now)
    after = rotation_index(11, interval, now=now + timedelta(seconds=seconds))

    assert after == (before + 1) % 11


def test_an_unknown_interval_falls_back_to_daily_rather_than_raising():
    """The interval is read off a stored playlist, which may predate a renamed interval. A
    KeyError here would take down every feed that references it."""
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)

    assert rotation_index(6, "fortnightly", now=now) == rotation_index(6, "daily", now=now)


def test_an_empty_playlist_indexes_to_zero_rather_than_dividing_by_zero():
    assert rotation_index(0, "daily") == 0


def test_the_index_always_lands_inside_the_playlist():
    """It is used directly as a list subscript."""
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
    for count in range(1, 13):
        for offset in (0, 1, 5, 100):
            assert 0 <= rotation_index(count, "daily", now=now, offset=offset) < count


# ---------------------------------------------------------------------------------------------
# The cursor pull.
# ---------------------------------------------------------------------------------------------


def test_next_starts_at_the_beginning_when_the_device_has_no_position(client, archive):
    _work(archive, "aaa1111-first-work-here", title="First")
    _work(archive, "bbb2222-second-work-ok", title="Second")
    playlist = _save(client)

    body = client.get(f"/feed/{playlist['id']}/next").json()

    assert body["index"] == 0
    assert body["count"] == 2


def test_next_advances_from_the_cursor_the_device_reports(client, archive):
    _work(archive, "aaa1111-first-work-here", title="First")
    _work(archive, "bbb2222-second-work-ok", title="Second")
    playlist = _save(client)

    first = client.get(f"/feed/{playlist['id']}/next").json()
    second = client.get(
        f"/feed/{playlist['id']}/next", params={"after": first["next_after"]}
    ).json()

    assert second["index"] == 1
    assert second["work_id"] != first["work_id"]


def test_next_wraps_at_the_end(client, archive):
    """A panel left running for a year must come back round rather than stopping."""
    _work(archive, "aaa1111-first-work-here", title="First")
    _work(archive, "bbb2222-second-work-ok", title="Second")
    playlist = _save(client)

    last = client.get(f"/feed/{playlist['id']}/next", params={"after": "bbb2222-second-work-ok"})

    assert last.json()["index"] == 0


def test_an_unknown_cursor_restarts_rather_than_failing(client, archive):
    """The work the device last showed may have been removed from the archive since. Restarting
    is the recoverable answer; a 404 leaves the frame dark forever."""
    _work(archive, "aaa1111-first-work-here", title="First")
    playlist = _save(client)

    body = client.get(f"/feed/{playlist['id']}/next", params={"after": "gone-from-the-archive"})

    assert body.status_code == 200
    assert body.json()["index"] == 0


def test_next_hands_back_a_url_the_device_can_fetch(client, archive):
    """The device is told where the image is rather than being sent the image, so it can skip a
    work it already holds."""
    _work(archive, "aaa1111-first-work-here", title="First")
    playlist = _save(client)

    body = client.get(f"/feed/{playlist['id']}/next").json()
    fetched = client.get(body["image_url"].replace("http://testserver", ""))

    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("image/")


def test_next_carries_the_metadata_a_caption_needs(client, archive):
    _work(archive, "aaa1111-first-work-here", title="A Real Title")
    playlist = _save(client)

    body = client.get(f"/feed/{playlist['id']}/next").json()

    assert body["title"] == "A Real Title"
    assert body["artist"] == "A Painter"
    assert body["year"] == 1650


def test_bounds_only_year_min_appears_in_saved_feed_item_metadata(client, archive):
    """year_min without free-text year must reach feed captions (#924)."""
    work_id = "ccc3333-bounds-only-year"
    directory = archive / work_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "work_id": work_id,
                "title": "Tower of Babel",
                "artist": {"name": "A Painter"},
                "year": None,
                "year_min": 1565,
                "year_max": 1568,
                "subject": {},
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGB", (80, 60), (30, 60, 90)).save(directory / "master.jpeg", "JPEG")
    api_main._sidecars_cache = None

    saved = _save(client)
    manifest = client.get(f"/feed/{saved['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    item = next(row for row in manifest.json()["items"] if row["work_id"] == work_id)
    assert item["year"] == 1565


def test_bounds_only_year_min_appears_in_feed_next_metadata(client, archive):
    """year_min without free-text year must reach resolved feed rotation items (#924)."""
    work_id = "eee5555-bounds-only-next"
    directory = archive / work_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "work_id": work_id,
                "title": "Tower of Babel",
                "artist": {"name": "A Painter"},
                "year": None,
                "year_min": 1565,
                "year_max": 1568,
                "subject": {},
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGB", (80, 60), (30, 60, 90)).save(directory / "master.jpeg", "JPEG")
    api_main._sidecars_cache = None

    saved = _save(client)
    body = client.get(f"/feed/{saved['id']}/next").json()
    assert body["work_id"] == work_id
    assert body["year"] == 1565


def test_bounds_only_year_min_appears_in_preview_item_metadata(client, archive):
    """year_min without free-text year must reach preview captions (#924)."""
    work_id = "ddd4444-bounds-only-preview"
    directory = archive / work_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "work_id": work_id,
                "title": "Tower of Babel",
                "artist": {"name": "A Painter"},
                "year": None,
                "year_min": 1565,
                "year_max": 1568,
                "subject": {},
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGB", (80, 60), (30, 60, 90)).save(directory / "master.jpeg", "JPEG")
    api_main._sidecars_cache = None

    preview = client.post("/eink/playlist/preview", json={"spec": {}, "sample": 10})
    assert preview.status_code == 200, preview.text
    item = next(row for row in preview.json()["items"] if row["work_id"] == work_id)
    assert item["year"] == 1565


# ---------------------------------------------------------------------------------------------
# Indexed access and unknown playlists.
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["current", "next", "image/0"])
def test_an_unknown_playlist_is_a_404_on_every_feed_url(client, archive, path):
    response = client.get(f"/feed/no-such-playlist/{path}")

    assert response.status_code == 404
    assert "no playlist" in response.json()["detail"]


@pytest.mark.parametrize("index", [-1, 2, 99])
def test_an_out_of_range_index_names_the_range(client, archive, index):
    """The device computed the index itself, so telling it the valid range is what lets it
    recover without a round trip."""
    _work(archive, "aaa1111-first-work-here", title="First")
    _work(archive, "bbb2222-second-work-ok", title="Second")
    playlist = _save(client)

    response = client.get(f"/feed/{playlist['id']}/image/{index}")

    assert response.status_code == 404
    assert "0..1" in response.json()["detail"]


def test_each_index_serves_its_own_work(client, archive):
    _work(archive, "aaa1111-first-work-here", title="First")
    _work(archive, "bbb2222-second-work-ok", title="Second")
    playlist = _save(client)

    first = client.get(f"/feed/{playlist['id']}/image/0")
    second = client.get(f"/feed/{playlist['id']}/image/1")

    assert first.status_code == second.status_code == 200
    assert first.headers["X-Work-Id"] == "aaa1111-first-work-here"
    assert second.headers["X-Work-Id"] == "bbb2222-second-work-ok"


# ---------------------------------------------------------------------------------------------
# Saving a playlist.
# ---------------------------------------------------------------------------------------------


def test_a_saved_playlist_reports_what_it_resolves_to(client, archive):
    """The count is the only feedback an author gets that their query matched anything."""
    _work(archive, "aaa1111-first-work-here", title="First")

    saved = _save(client)

    assert saved["resolved_count"] == 1
    assert saved["feed_url"].endswith(f"/feed/{saved['id']}/current")


def test_saving_with_an_id_updates_rather_than_duplicating(client, archive):
    """Editing a playlist must not leave the old one behind, or a device still polling the old
    feed keeps showing the query the author just replaced."""
    _work(archive, "aaa1111-first-work-here", title="First")
    saved = _save(client, name="Original")

    updated = _save(client, id=saved["id"], name="Renamed")

    rows = client.get("/eink/playlists").json()["playlists"]
    assert updated["id"] == saved["id"]
    assert [row["name"] for row in rows] == ["Renamed"]


def test_updating_an_unknown_playlist_is_a_404(client, archive):
    response = client.post(
        "/eink/playlists", json={"id": "nope", "name": "X", "spec": {}, "interval": "daily"}
    )

    assert response.status_code == 404


@pytest.mark.parametrize("interval", ["yearly", "", "1h", "DAILY"])
def test_an_unknown_interval_is_refused_at_save_time(client, archive, interval):
    """Stored unchecked, it silently becomes `daily` at render time — so the author sets hourly,
    sees daily, and has nothing to tell them why."""
    response = client.post("/eink/playlists", json={"name": "X", "spec": {}, "interval": interval})

    assert response.status_code == 400
    assert "interval must be one of" in response.json()["detail"]


@pytest.mark.parametrize("dither", ["none", "floyd-steinberg", "atkinson"])
def test_every_supported_dither_is_accepted(client, archive, dither):
    _work(archive, "aaa1111-first-work-here", title="First")

    assert _save(client, dither=dither)["dither"] == dither


@pytest.mark.parametrize("dither", ["ordered", "", "Floyd-Steinberg"])
def test_an_unsupported_dither_is_refused_and_the_options_listed(client, archive, dither):
    """Dither is what makes a four-colour panel legible. A silent fallback would ship a
    posterised image the author never chose."""
    response = client.post(
        "/eink/playlists", json={"name": "X", "spec": {}, "interval": "daily", "dither": dither}
    )

    assert response.status_code == 400
    assert "none|floyd-steinberg|atkinson" in response.json()["detail"]


def test_an_unknown_target_is_refused(client, archive):
    """The target is a physical panel's geometry. An unknown one has no dimensions to render at."""
    response = client.post(
        "/eink/playlists",
        json={"name": "X", "spec": {}, "interval": "daily", "target": "no-such-panel"},
    )

    assert response.status_code == 400


def test_a_malformed_spec_is_refused_before_it_is_stored(client, archive):
    """The comment on that line says "validate before storing", and BEFORE is the whole property.

    A malformed spec is refused either way — resolving it fails too — so a test that only checked
    the status code passes against a version that stores the playlist first and then errors. What
    separates them is what is left behind: a persisted playlist that cannot resolve, sitting in
    the list, with a feed URL a device can already be polling.
    """
    response = client.post(
        "/eink/playlists",
        json={"name": "X", "spec": {"sort": "no-such-sort-order"}, "interval": "daily"},
    )

    assert response.status_code == 400
    assert client.get("/eink/playlists").json()["playlists"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"name": "X", "spec": {}, "interval": "yearly"},
        {"name": "X", "spec": {}, "interval": "daily", "dither": "ordered"},
        {"name": "X", "spec": {}, "interval": "daily", "target": "no-such-panel"},
        {"name": "X", "spec": {}, "interval": "daily", "fit": "squish"},
    ],
)
def test_no_refused_save_leaves_a_playlist_behind(client, archive, body):
    """Every validation on this endpoint runs before the store, not after."""
    assert client.post("/eink/playlists", json=body).status_code == 400
    assert client.get("/eink/playlists").json()["playlists"] == []


def test_an_unknown_fit_is_refused(client, archive):
    response = client.post(
        "/eink/playlists",
        json={"name": "X", "spec": {}, "interval": "daily", "fit": "squish"},
    )

    assert response.status_code == 400


@pytest.fixture
def diverse_archive(archive, tmp_path, monkeypatch):
    ids = ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"]
    for wid, colour in zip(ids, [(220, 40, 40), (210, 50, 50), (40, 70, 220)], strict=True):
        _work(archive, wid, title=wid)
        Image.new("RGB", (80, 60), colour).save(archive / wid / "master.jpeg")
    ratings = tmp_path / "ratings.jsonl"
    ratings.write_text(
        "\n".join(
            json.dumps({"work_id": wid, "fit": 9, "quality": quality})
            for wid, quality in zip(ids, [9, 8, 7], strict=True)
        )
    )
    monkeypatch.setattr(api_store, "RATINGS_LOG", ratings)
    monkeypatch.setattr(api_main, "_ratings_cache", None)
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])
    return {"sort": "fit", "min_fit": 8, "limit": 2, "selection_mode": "preference-diverse"}


@pytest.mark.parametrize("write", [False, True])
def test_preference_diverse_preview_saved_feed_and_exports_agree(
    client, archive, diverse_archive, tmp_path, write
):
    # This is the companion's payload, with no caller-supplied evidence.
    spec = diverse_archive
    preview = client.post("/eink/playlist/preview", json={"spec": spec})
    assert preview.status_code == 200, preview.text
    selected = preview.json()["work_ids"]
    assert set(selected) == {"aaa1111-red-work", "ccc3333-blue-work"}
    saved = _save(client, spec=spec)
    assert saved["resolved_count"] == 2
    listed = client.get("/eink/playlists")
    assert listed.status_code == 200
    assert listed.json()["playlists"][0]["resolved_count"] == 2
    manifest = client.get(f"/feed/{saved['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    assert [row["work_id"] for row in manifest.json()["items"]] == selected
    after = ""
    for expected in selected:
        nxt = client.get(f"/feed/{saved['id']}/next", params={"after": after})
        assert nxt.status_code == 200, nxt.text
        assert nxt.json()["work_id"] == expected
        image = client.get(nxt.json()["image_url"])
        assert image.status_code == 200, image.text
        assert image.headers["X-Work-Id"] == expected
        after = expected
    for index, request in enumerate([{"spec": spec}, {"playlist_id": saved["id"]}]):
        card = tmp_path / f"card-{index}"
        exported = client.post(
            "/eink/playlist/export", json={**request, "path": str(card), "write": write}
        )
        assert exported.status_code == 200, exported.text
        assert exported.json()["selected"] == 2
        assert [row["work_id"] for row in exported.json()["render_evidence"]] == selected
        assert exported.json()["written"] == 2
        if write:
            manifest = json.loads((card / "playlist.json").read_text())
            assert [row["work_id"] for row in manifest["items"]] == selected
            for row in manifest["items"]:
                with Image.open(card / row["file"]) as image:
                    assert image.format == "PNG"
            assert exported.json()["bytes_written"] > 0
        else:
            assert not card.exists(), "dry-run must not write a card"


def test_preference_diverse_mixed_pool_one_missing_quality_refuses_without_writes(
    client, archive, diverse_archive, tmp_path, monkeypatch
):
    """One fit-only history row in an otherwise valid pool names recovery and writes nothing."""
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])
    api_store.RATINGS_LOG.write_text(
        "\n".join(
            [
                json.dumps({"work_id": "aaa1111-red-work", "fit": 9, "quality": 9}),
                json.dumps({"work_id": "bbb2222-near-red", "fit": 9}),
                json.dumps({"work_id": "ccc3333-blue-work", "fit": 9, "quality": 7}),
            ]
        )
    )
    api_main._ratings_cache = None
    spec = diverse_archive
    # Seed delivery state that must survive preview/save/export refusal.
    good_spec = {**diverse_archive, "min_quality": 1}
    saved = _save(client, spec=good_spec)
    before_bytes = api_main._playlists.path.read_bytes()
    good_card = tmp_path / "card-good"
    good_export = client.post(
        "/eink/playlist/export",
        json={"playlist_id": saved["id"], "path": str(good_card), "write": True},
    )
    assert good_export.status_code == 200, good_export.text
    good_manifest = (good_card / "playlist.json").read_bytes()

    preview = client.post("/eink/playlist/preview", json={"spec": spec})
    assert preview.status_code == 400, preview.text
    detail = preview.json()["detail"]
    assert "bbb2222-near-red" in detail
    assert "missing quality evidence" in detail
    assert "rate the work" in detail
    assert "min_quality" in detail
    refused_save = client.post("/eink/playlists", json={"name": "Should not save", "spec": spec})
    assert refused_save.status_code == 400, refused_save.text
    assert api_main._playlists.path.read_bytes() == before_bytes
    bad_card = tmp_path / "card-bad"
    exported = client.post(
        "/eink/playlist/export", json={"spec": spec, "path": str(bad_card), "write": True}
    )
    assert exported.status_code == 400, exported.text
    assert not bad_card.exists()
    assert (good_card / "playlist.json").read_bytes() == good_manifest
    repeat_good = client.post(
        "/eink/playlist/export",
        json={
            "playlist_id": saved["id"],
            "path": str(tmp_path / "card-good-repeat"),
            "write": True,
        },
    )
    assert repeat_good.status_code == 200, repeat_good.text
    assert (
        json.loads((tmp_path / "card-good-repeat" / "playlist.json").read_text())["items"]
        == json.loads(good_manifest.decode())["items"]
    )


@pytest.mark.parametrize("write", [False, True])
def test_preference_diverse_min_quality_filter_agrees_across_delivery_paths(
    client, archive, diverse_archive, tmp_path, monkeypatch, write
):
    """min_quality drops unrated works before evidence derivation; delivery paths match."""
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])
    api_store.RATINGS_LOG.write_text(
        "\n".join(
            [
                json.dumps({"work_id": "aaa1111-red-work", "fit": 9, "quality": 9}),
                json.dumps({"work_id": "bbb2222-near-red", "fit": 9}),
                json.dumps({"work_id": "ccc3333-blue-work", "fit": 9, "quality": 7}),
            ]
        )
    )
    api_main._ratings_cache = None
    spec = {**diverse_archive, "min_quality": 1}
    preview = client.post("/eink/playlist/preview", json={"spec": spec})
    assert preview.status_code == 200, preview.text
    selected = preview.json()["work_ids"]
    assert selected == ["aaa1111-red-work", "ccc3333-blue-work"]
    saved = _save(client, spec=spec)
    assert saved["resolved_count"] == 2
    manifest = client.get(f"/feed/{saved['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    assert [row["work_id"] for row in manifest.json()["items"]] == selected
    after = ""
    for expected in selected:
        nxt = client.get(f"/feed/{saved['id']}/next", params={"after": after})
        assert nxt.status_code == 200, nxt.text
        assert nxt.json()["work_id"] == expected
        after = expected
    card = tmp_path / "card-minq"
    exported = client.post(
        "/eink/playlist/export", json={"spec": spec, "path": str(card), "write": write}
    )
    assert exported.status_code == 200, exported.text
    assert [row["work_id"] for row in exported.json()["render_evidence"]] == selected
    if write:
        written = json.loads((card / "playlist.json").read_text())
        assert [row["work_id"] for row in written["items"]] == selected
    else:
        assert not card.exists()
    saved_export = client.post(
        "/eink/playlist/export",
        json={
            "playlist_id": saved["id"],
            "path": str(tmp_path / "card-saved-minq"),
            "write": write,
        },
    )
    assert saved_export.status_code == 200, saved_export.text
    assert [row["work_id"] for row in saved_export.json()["render_evidence"]] == selected


def test_preference_diverse_explicit_preview_evidence_overrides_server_derivation(
    client, archive, diverse_archive
):
    """Explicit preview maps change selection without touching server-owned delivery."""
    ids = ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"]
    supplied = {
        "quality_scores": dict(zip(ids, [1, 10, 1], strict=True)),
        "embeddings": dict(zip(ids, [[1, 0], [1, 0], [0, 1]], strict=True)),
    }
    preview = client.post("/eink/playlist/preview", json={"spec": diverse_archive, **supplied})
    assert preview.status_code == 200, preview.text
    assert preview.json()["work_ids"][0] == "bbb2222-near-red"
    saved = client.post(
        "/eink/playlists", json={"name": "Server derived", "spec": diverse_archive, **supplied}
    )
    assert saved.status_code == 200, saved.text
    manifest = client.get(f"/feed/{saved.json()['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    server_ids = [row["work_id"] for row in manifest.json()["items"]]
    assert server_ids == ["aaa1111-red-work", "ccc3333-blue-work"]
    assert server_ids != preview.json()["work_ids"]


def test_export_inline_spec_target_dither_fit_without_playlist_id(
    client, archive, tmp_path, monkeypatch
):
    """Inline export must consume conflicting body fields when playlist_id is absent.

    ``eink_playlist_export`` resolves ``spec`` from the body and uses the body's
    ``target``, ``dither`` and ``fit`` when no saved playlist overrides them
    (main.py). The SD manifest records the applied dither and effective fit.
    """
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])
    wid = "exp-inline-wid"
    _work(archive, wid, title="Inline precedence")
    _work(archive, "exp-inline-excluded", title="Excluded")
    spec = {"not_tags": ["exclude:inline"], "sort": "as-filtered"}
    metadata = archive / "exp-inline-excluded" / "meta.json"
    row = json.loads(metadata.read_text())
    row["subject"] = {"content_tags": [{"id": "exclude:inline"}]}
    metadata.write_text(json.dumps(row))

    card = tmp_path / "card-inline"
    exported = client.post(
        "/eink/playlist/export",
        json={
            "spec": spec,
            "path": str(card),
            "write": True,
            "overwrite": True,
            "target": "generic-mono-1bit",
            "dither": "atkinson",
            "fit": "cover",
        },
    )
    assert exported.status_code == 200, exported.text
    assert exported.json()["target"] == "generic-mono-1bit"
    assert exported.json()["selected"] == 1
    assert exported.json()["written"] == 1
    assert [row["work_id"] for row in exported.json()["render_evidence"]] == [wid]
    manifest = json.loads((card / "playlist.json").read_text())
    assert manifest["render"]["dither"] == "atkinson"
    assert manifest["render"]["fit"] == "cover"
    assert [item["work_id"] for item in manifest["items"]] == [wid]
    assert all((card / item["file"]).is_file() for item in manifest["items"])


def test_export_saved_playlist_overrides_inline_target_dither_fit(
    client, archive, tmp_path, monkeypatch
):
    """When ``playlist_id`` is set, saved target/dither/fit override conflicting inline fields.

    The export endpoint replaces inline ``spec``, ``target``, ``dither`` and ``fit``
    with the saved playlist's stored values (main.py). The returned ``target`` key
    and SD manifest must reflect the saved settings, not the inline body.
    """
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])
    wid = "exp-saved-wid"
    _work(archive, wid, title="Saved precedence")
    wid2 = "exp-saved-wid-2"
    _work(archive, wid2, title="Saved precedence two")
    inline_wid = "exp-inline-only"
    _work(archive, inline_wid, title="Inline only")
    saved_ids = {wid, wid2}
    for work_id, tag in (
        (wid, "selection:saved"),
        (wid2, "selection:saved"),
        (inline_wid, "selection:inline"),
    ):
        metadata = archive / work_id / "meta.json"
        row = json.loads(metadata.read_text())
        row["subject"] = {"content_tags": [{"id": tag}]}
        metadata.write_text(json.dumps(row))
    spec = {"all_tags": ["selection:saved"], "sort": "as-filtered"}

    saved = _save(
        client,
        spec=spec,
        target="gooddisplay-315-diy",
        dither="floyd-steinberg",
        fit="contain",
    )
    card = tmp_path / "card-saved"
    exported = client.post(
        "/eink/playlist/export",
        json={
            "playlist_id": saved["id"],
            "spec": {"all_tags": ["selection:inline"], "sort": "as-filtered"},
            "path": str(card),
            "write": True,
            "overwrite": True,
            "target": "samsung-em32dx",
            "dither": "atkinson",
            "fit": "cover",
        },
    )
    assert exported.status_code == 200, exported.text
    assert exported.json()["target"] == "gooddisplay-315-diy"
    # Complete delivered membership: the response counts, the render
    # evidence, the on-card manifest and the files on the card all name
    # exactly the saved selection — never the inline-only work.
    assert exported.json()["selected"] == len(saved_ids)
    assert exported.json()["written"] == len(saved_ids)
    assert {row["work_id"] for row in exported.json()["render_evidence"]} == saved_ids
    manifest = json.loads((card / "playlist.json").read_text())
    assert manifest["render"]["dither"] == "floyd-steinberg"
    assert manifest["render"]["fit"] == "contain"
    assert {item["work_id"] for item in manifest["items"]} == saved_ids
    assert inline_wid not in {item["work_id"] for item in manifest["items"]}
    assert all((card / item["file"]).is_file() for item in manifest["items"])


def test_year_zero_lower_bound_agrees_across_preview_saved_feed_and_export(
    client, archive, tmp_path, monkeypatch
):
    """An explicit year_from=0 filters on every delivery path, not just the preview (#806)."""
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])
    _work(archive, "aaa1111-dated", title="Dated")
    _work(archive, "bbb2222-undated", title="Undated")
    meta_path = archive / "bbb2222-undated" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["year"] = None
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    api_main._sidecars_cache = None
    spec = {"year_from": 0}

    preview = client.post("/eink/playlist/preview", json={"spec": spec})
    assert preview.status_code == 200, preview.text
    assert preview.json()["work_ids"] == ["aaa1111-dated"]
    assert preview.json()["coverage"]["excluded_for_missing_metadata"]["no year"] == 1

    saved = _save(client, spec=spec)
    assert saved["resolved_count"] == 1
    manifest = client.get(f"/feed/{saved['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    assert [row["work_id"] for row in manifest.json()["items"]] == ["aaa1111-dated"]

    card = tmp_path / "card"
    exported = client.post(
        "/eink/playlist/export", json={"spec": spec, "path": str(card), "write": True}
    )
    assert exported.status_code == 200, exported.text
    assert exported.json()["selected"] == 1
    written = json.loads((card / "playlist.json").read_text())
    assert [row["work_id"] for row in written["items"]] == ["aaa1111-dated"]


def test_preview_rejects_non_integer_year_bound(client):
    response = client.post("/eink/playlist/preview", json={"spec": {"year_from": ""}})
    assert response.status_code == 400
    assert response.json()["detail"] == "year_from must be an integer or null"


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("missing", ["quality", "master", "unreadable", "zero-vector"])
def test_preference_diverse_invalid_evidence_never_commits(
    client, archive, diverse_archive, tmp_path, update, missing
):
    existing = _save(client, name="Original") if update else None
    before = api_main._playlists.path.read_bytes() if existing else None
    if missing == "quality":
        api_store.RATINGS_LOG.write_text(
            "\n".join(
                json.dumps({"work_id": wid, "fit": 9})
                for wid in ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"]
            )
        )
        api_main._ratings_cache = None
    elif missing == "master":
        (archive / "aaa1111-red-work" / "master.jpeg").unlink()
    elif missing == "unreadable":
        (archive / "aaa1111-red-work" / "master.jpeg").write_text("not an image")
    else:
        Image.new("RGB", (80, 60), (0, 0, 0)).save(archive / "aaa1111-red-work" / "master.jpeg")
    response = client.post(
        "/eink/playlists",
        json={
            "id": existing["id"] if existing else None,
            "name": "Changed",
            "spec": diverse_archive,
        },
    )
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "evidence" in detail or "embedding" in detail
    if missing == "quality":
        assert "missing quality evidence" in detail
        assert "rate the work" in detail
        assert "aaa1111-red-work" in detail
    if existing:
        assert api_main._playlists.path.read_bytes() == before
    else:
        assert not api_main._playlists.path.exists()
    listed = client.get("/eink/playlists")
    assert listed.status_code == 200
    assert [row["name"] for row in listed.json()["playlists"]] == (["Original"] if update else [])
    # Both export routes must refuse the same evidence without creating output.
    bad = _eink.SavedPlaylist.new("Old bad entry", diverse_archive)
    api_main._playlists.save(bad)
    for request in [{"spec": diverse_archive}, {"playlist_id": bad.id}]:
        exported = client.post(
            "/eink/playlist/export", json={**request, "path": str(tmp_path / "card")}
        )
        assert exported.status_code == 400, exported.text
    assert not (tmp_path / "card").exists()
    rows = {row["id"]: row for row in client.get("/eink/playlists").json()["playlists"]}
    assert rows[bad.id]["resolved_count"] is None
    assert rows[bad.id]["error"]
    for endpoint in ["manifest.json", "next", "current", "image/0"]:
        assert client.get(f"/feed/{bad.id}/{endpoint}").status_code == 400


def test_preference_diverse_filters_before_deriving_and_resolves_live(
    client, archive, diverse_archive
):
    _work(archive, "ddd4444-filtered-out", title="No master outside filter", master=False)
    saved = _save(client, spec=diverse_archive)
    # A missing master outside min_fit must not invalidate the selection.
    first = client.get(f"/feed/{saved['id']}/manifest.json")
    assert first.status_code == 200, first.text
    assert "ddd4444-filtered-out" not in [r["work_id"] for r in first.json()["items"]]
    with api_store.RATINGS_LOG.open("a") as log:
        log.write("\n" + json.dumps({"work_id": "ddd4444-filtered-out", "fit": 9, "quality": 9}))
    changed = client.get(f"/feed/{saved['id']}/manifest.json")
    assert changed.status_code == 400, "saved specs must re-resolve newly matching evidence"
    assert "ddd4444-filtered-out" in changed.json()["detail"]


def test_preference_diverse_preview_keeps_explicit_evidence(client, archive, diverse_archive):
    ids = ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"]
    supplied = {
        "quality_scores": dict(zip(ids, [1, 10, 1], strict=True)),
        "embeddings": dict(zip(ids, [[1, 0], [1, 0], [0, 1]], strict=True)),
    }
    response = client.post("/eink/playlist/preview", json={"spec": diverse_archive, **supplied})
    assert response.status_code == 200, response.text
    assert response.json()["work_ids"][0] == "bbb2222-near-red"
    for field in ["quality_scores", "embeddings"]:
        # Deriving an omitted sibling must not replace the explicitly empty mapping.
        for evidence in [{**supplied, field: {}}, {field: {}}]:
            refused = client.post(
                "/eink/playlist/preview", json={"spec": diverse_archive, **evidence}
            )
            assert refused.status_code == 400, "explicit empty evidence must not be re-derived"
            assert "evidence" in refused.json()["detail"]


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize(
    "fields",
    [("quality_scores",), ("embeddings",), ("quality_scores", "embeddings")],
    ids=["quality_scores", "embeddings", "both"],
)
def test_preference_diverse_caller_evidence_is_preview_only(
    client, archive, diverse_archive, tmp_path, monkeypatch, fields, write
):
    ids = ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"]
    evidence = {
        "quality_scores": dict(zip(ids, [1, 10, 1], strict=True)),
        "embeddings": dict(zip(ids, [[1, 0], [0, 1], [1, 0]], strict=True)),
    }
    supplied = {field: evidence[field] for field in fields}
    target = RenderTarget("preview-contract", "Preview contract", 40, 20, "spectra6")
    monkeypatch.setitem(TARGETS, target.key, target)
    builder = Mock(wraps=api_main._build_eink_playlist)
    derive = Mock(wraps=api_main._derived_preference_evidence)
    monkeypatch.setattr(api_main, "_build_eink_playlist", builder)
    monkeypatch.setattr(api_main, "_derived_preference_evidence", derive)

    baseline = client.post("/eink/playlist/preview", json={"spec": diverse_archive})
    assert baseline.status_code == 200, baseline.text
    server_ids = baseline.json()["work_ids"]
    assert server_ids == [ids[0], ids[2]]

    derive.reset_mock()
    preview = client.post("/eink/playlist/preview", json={"spec": diverse_archive, **supplied})
    assert preview.status_code == 200, preview.text
    expected = [ids[1], ids[2]] if "quality_scores" in fields else [ids[0], ids[1]]
    assert preview.json()["work_ids"] == expected
    assert expected != server_ids
    for field in fields:
        assert builder.call_args.kwargs[field] == supplied[field]
    if len(fields) == 2:
        derive.assert_not_called()
    else:
        derive.assert_called_once()
        assert derive.call_args.kwargs == {
            "include_quality": "quality_scores" not in fields,
            "include_embeddings": "embeddings" not in fields,
        }

    # Overrides belong to one request; a later preview must derive fresh evidence.
    builder.reset_mock()
    derive.reset_mock()
    following = client.post("/eink/playlist/preview", json={"spec": diverse_archive})
    assert following.status_code == 200, following.text
    assert following.json()["work_ids"] == server_ids
    builder.assert_called_once()
    assert builder.call_args.kwargs["quality_scores"] is None
    assert builder.call_args.kwargs["embeddings"] is None
    derive.assert_called_once()
    assert derive.call_args.kwargs == {"include_quality": True, "include_embeddings": True}

    # Save/export ignore undeclared maps, even empty ones that invalidate preview.
    delivery_evidence = supplied if write else {field: {} for field in fields}
    if not write:
        refused = client.post(
            "/eink/playlist/preview", json={"spec": diverse_archive, **delivery_evidence}
        )
        assert refused.status_code == 400, refused.text
    saved = _save(client, spec=diverse_archive, target=target.key, **delivery_evidence)
    playlist = api_main._playlists.get(saved["id"])
    assert playlist.spec == diverse_archive
    stored = json.loads(api_main._playlists.path.read_text())
    assert "quality_scores" not in stored["playlists"][playlist.id]
    assert "embeddings" not in stored["playlists"][playlist.id]

    builder.reset_mock()
    derive.reset_mock()
    resolved = api_main._resolve_playlist(playlist)
    assert [row["work_id"] for row in resolved] == server_ids
    builder.assert_called_once()
    assert "quality_scores" not in builder.call_args.kwargs
    assert "embeddings" not in builder.call_args.kwargs
    derive.assert_called_once()
    assert derive.call_args.kwargs == {"include_quality": True, "include_embeddings": True}

    # Served membership also remains on the server-owned path after the override.
    builder.reset_mock()
    derive.reset_mock()
    manifest = client.get(f"/feed/{saved['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    assert [row["work_id"] for row in manifest.json()["items"]] == server_ids
    builder.assert_called_once()
    assert "quality_scores" not in builder.call_args.kwargs
    assert "embeddings" not in builder.call_args.kwargs
    derive.assert_called_once()
    assert derive.call_args.kwargs == {"include_quality": True, "include_embeddings": True}

    for index, request in enumerate([{"spec": diverse_archive}, {"playlist_id": saved["id"]}]):
        builder.reset_mock()
        derive.reset_mock()
        card = tmp_path / f"preview-contract-{index}"
        exported = client.post(
            "/eink/playlist/export",
            json={
                **request,
                **delivery_evidence,
                "target": target.key,
                "path": str(card),
                "write": write,
            },
        )
        assert exported.status_code == 200, exported.text
        assert [row["work_id"] for row in exported.json()["render_evidence"]] == server_ids
        builder.assert_called_once()
        assert "quality_scores" not in builder.call_args.kwargs
        assert "embeddings" not in builder.call_args.kwargs
        derive.assert_called_once()
        assert derive.call_args.kwargs == {"include_quality": True, "include_embeddings": True}
        if write:
            written = json.loads((card / "playlist.json").read_text())
            assert [row["work_id"] for row in written["items"]] == server_ids
        else:
            assert not card.exists()


@pytest.mark.parametrize("field", ["quality_scores", "embeddings"])
@pytest.mark.parametrize("endpoint", ["preview", "export"])
def test_eink_caller_evidence_inside_spec_is_rejected(
    client, archive, diverse_archive, tmp_path, monkeypatch, field, endpoint
):
    # Evidence is a preview request input, never part of the reusable selection spec.
    builder = Mock(wraps=api_main._build_eink_playlist)
    monkeypatch.setattr(api_main, "_build_eink_playlist", builder)
    card = tmp_path / "invalid-evidence-spec"
    response = client.post(
        f"/eink/playlist/{endpoint}",
        json={"spec": {**diverse_archive, field: {}}, "path": str(card), "write": True},
    )
    assert response.status_code == 400, response.text
    assert "unknown playlist field(s)" in response.json()["detail"]
    assert field in response.json()["detail"]
    builder.assert_not_called()
    assert not card.exists()


def test_eink_openapi_describes_preview_only_evidence(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200, response.text
    schema = response.json()
    models = {}
    for endpoint, model_name in [("preview", "PlaylistIn"), ("export", "ExportIn")]:
        operation = schema["paths"][f"/eink/playlist/{endpoint}"]["post"]
        request_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        assert request_schema["$ref"] == f"#/components/schemas/{model_name}"
        model = schema["components"]["schemas"][model_name]
        models[endpoint] = model
        assert "server-owned" in model["description"]
        assert "preview-only" in model["description"]
        assert "not guaranteed" in model["description"]
        for field in ["quality_scores", "embeddings"]:
            assert field in model["description"]
            assert field in model["properties"]["spec"]["description"]
        assert "not guaranteed" in model["properties"]["spec"]["description"]
        assert "top-level" in model["properties"]["spec"]["description"]
        assert (
            "putting either mapping inside spec returns http 400"
            in model["properties"]["spec"]["description"].lower()
        )
    preview = schema["paths"]["/eink/playlist/preview"]["post"]["description"]
    assert "preview-only" in preview
    assert "applies to this request only" in preview
    assert "later previews without mappings derive server-owned evidence again" in preview
    assert "not saved or reused by" in models["preview"]["description"]
    assert "server-owned evidence" in preview
    assert "matching their selection is not guaranteed" in preview
    assert "Ordered mode ignores caller quality_scores/embeddings" in preview
    assert "ordered mode ignores them" in models["preview"]["properties"]["spec"]["description"]
    for field in ["quality_scores", "embeddings"]:
        description = schema["components"]["schemas"]["PlaylistIn"]["properties"][field][
            "description"
        ]
        assert "Preview-only" in description
        assert "Omission derives server-owned" in description
        sibling = "embeddings" if field == "quality_scores" else "quality_scores"
        assert f"independently of {sibling}" in description
        assert "empty mapping is invalid and returns HTTP 400" in description
        assert "ordered mode ignores this mapping" in description
        assert "Saved/served and exported selections use server-owned" in description
        assert "not guaranteed" in description
        assert field not in schema["components"]["schemas"]["ExportIn"]["properties"]
    export = schema["paths"]["/eink/playlist/export"]["post"]["description"]
    assert "server-owned evidence" in export
    assert "preview-only" in export
    for description in [export, models["export"]["description"]]:
        assert "Undeclared quality_scores/embeddings fields are ignored" in description
        assert "including empty mappings" in description
    assert "Selection is resolved live" in export
    assert "even when the preview did not supply caller evidence" in export
    export_fields = models["export"]["properties"]
    assert "ignored when playlist_id is supplied" in export_fields["spec"]["description"]
    assert "ratings and embeddings from local masters" in export_fields["spec"]["description"]
    assert (
        "are ignored as top-level export fields, including empty mappings"
        in export_fields["spec"]["description"]
    )
    saved_export = export_fields["playlist_id"]["description"]
    assert "current server-owned evidence" in saved_export
    assert "preview-only caller quality_scores/embeddings" in saved_export
    assert "matching an overridden preview's selection is not guaranteed" in saved_export


def test_repeated_manifest_reuses_descriptors_and_keeps_ratings_live(
    client, archive, diverse_archive, monkeypatch
):
    saved = _save(client, spec=diverse_archive)
    url = f"/feed/{saved['id']}/manifest.json"
    # Resolve once with storage disabled to compare membership with no reuse.
    with monkeypatch.context() as uncached:
        uncached.setattr(api_main, "_visual_descriptor_cache", {})
        uncached.setattr(api_main, "_VISUAL_DESCRIPTOR_CACHE_MAX_ENTRIES", 0)
        baseline = client.get(url)
    assert baseline.status_code == 200, baseline.text
    monkeypatch.setattr(api_main, "_visual_descriptor_cache", {})
    reads = []
    original_compute = api_main._compute_visual_descriptor

    def counted_compute(source):
        reads.append(source.name)
        return original_compute(source)

    monkeypatch.setattr(api_main, "_compute_visual_descriptor", counted_compute)
    cold = client.get(url)
    warm = client.get(url)
    assert cold.status_code == warm.status_code == 200
    assert cold.json()["items"] == warm.json()["items"] == baseline.json()["items"]
    assert sorted(reads) == sorted(
        str(archive / wid / "master.jpeg")
        for wid in ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"]
    ), "manifest requests must decode each matching descriptor only once"
    rendered = client.get(f"/feed/{saved['id']}/image/0")
    assert rendered.status_code == 200, rendered.text
    assert len(reads) == 3, "response image rendering must not derive descriptors again"
    old_ids = [row["work_id"] for row in warm.json()["items"]]
    api_store.RATINGS_LOG.write_text(
        "\n".join(
            json.dumps({"work_id": wid, "fit": 9, "quality": quality})
            for wid, quality in zip(
                ["aaa1111-red-work", "bbb2222-near-red", "ccc3333-blue-work"],
                [1, 10, 1],
                strict=True,
            )
        )
    )
    changed = client.get(url)
    assert changed.status_code == 200
    assert [row["work_id"] for row in changed.json()["items"]] != old_ids
    assert len(reads) == 3, "ratings must stay live without decoding unchanged descriptors"

    # A new matching work must enter selection while the first three still hit.
    new_id = "ddd4444-new-work"
    _work(archive, new_id, title="New matching work")
    with api_store.RATINGS_LOG.open("a") as log:
        log.write("\n" + json.dumps({"work_id": new_id, "fit": 10, "quality": 10}))
    added = client.get(url)
    assert added.status_code == 200, added.text
    assert new_id in [row["work_id"] for row in added.json()["items"]]
    assert len(reads) == 4
    assert reads[-1] == str(archive / new_id / "master.jpeg")


@pytest.mark.parametrize("failure", ["missing", "unreadable", "access"])
def test_warm_descriptor_cache_preserves_http_evidence_failure(
    client, archive, diverse_archive, monkeypatch, failure
):
    saved = _save(client, spec=diverse_archive)
    url = f"/feed/{saved['id']}/manifest.json"
    assert client.get(url).status_code == 200
    master = archive / "aaa1111-red-work" / "master.jpeg"
    if failure == "missing":
        master.unlink()
    elif failure == "unreadable":
        master.write_text("not an image")
    else:
        original_open = Path.open

        def deny_master(path, *args, **kwargs):
            if path == master:
                raise PermissionError("test master access revoked")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", deny_master)
    for endpoint in ["manifest.json", "next", "current", "image/0"]:
        failed = client.get(f"/feed/{saved['id']}/{endpoint}")
        assert failed.status_code == 400, failed.text
        assert "evidence" in failed.json()["detail"]


_COUNT_FIRST = "aaa1111-first-work"
_COUNT_SECOND = "bbb2222-second-work"
_COUNT_SPEC = {"sort": "title"}
_EMPTY_SPEC = {"sort": "title", "artists": ["No Such Artist"]}


def _two_selected(archive: Path, masters: tuple[bool, bool]) -> None:
    _work(archive, _COUNT_FIRST, title="First", master=masters[0])
    _work(archive, _COUNT_SECOND, title="Second", master=masters[1])


def _count_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        TARGETS,
        "count-contract",
        RenderTarget("count-contract", "Count contract", 8, 6, "mono1bit"),
    )


def _save_count(client: TestClient, spec: dict) -> dict:
    return _save(client, spec=spec, target="count-contract", dither="none")


def _assert_empty_feed(client: TestClient, playlist_id: str) -> None:
    for path in ("current", "next", "image/0"):
        response = client.get(f"/feed/{playlist_id}/{path}")
        assert response.status_code == 404, path
        assert "no works with local images" in response.json()["detail"]


def test_mixed_master_feed_advertises_only_the_servable_image(client, archive, monkeypatch):
    """The saved feed drops the work with no master and serves the other one."""
    _count_target(monkeypatch)
    _two_selected(archive, (True, False))
    playlist = _save_count(client, _COUNT_SPEC)

    assert playlist["resolved_count"] == 1
    manifest = client.get(f"/feed/{playlist['id']}/manifest.json")
    assert manifest.status_code == 200, manifest.text
    assert [row["work_id"] for row in manifest.json()["items"]] == [_COUNT_FIRST]
    nxt = client.get(f"/feed/{playlist['id']}/next")
    assert nxt.status_code == 200, nxt.text
    body = nxt.json()
    assert body["count"] == 1
    assert body["work_id"] == _COUNT_FIRST
    image = client.get(body["image_url"].replace("http://testserver", ""))
    assert image.status_code == 200, image.text
    assert image.headers["X-Work-Id"] == _COUNT_FIRST


@pytest.mark.parametrize(
    ("masters", "spec", "selected_ids", "available_ids"),
    [
        ((True, False), _COUNT_SPEC, [_COUNT_FIRST, _COUNT_SECOND], [_COUNT_FIRST]),
        ((False, True), _COUNT_SPEC, [_COUNT_FIRST, _COUNT_SECOND], [_COUNT_SECOND]),
        ((True, True), _COUNT_SPEC, [_COUNT_FIRST, _COUNT_SECOND], [_COUNT_FIRST, _COUNT_SECOND]),
        ((False, False), _COUNT_SPEC, [_COUNT_FIRST, _COUNT_SECOND], []),
        ((True, False), _EMPTY_SPEC, [], []),
    ],
    ids=["missing-last", "missing-first", "all-master", "all-missing", "empty"],
)
def test_counts_across_preview_feed_and_export(
    client, archive, tmp_path, monkeypatch, masters, spec, selected_ids, available_ids
):
    """One unchanged archive and spec distinguish selection from delivery.

    A one-row preview may show either the available or missing work. Neither
    sample may change the full delivery total, feed membership or card output.
    """
    _count_target(monkeypatch)
    _two_selected(archive, masters)
    monkeypatch.setattr(api_store, "RATINGS_LOG", tmp_path / "ratings.jsonl")
    monkeypatch.setattr(api_main, "_ratings_cache", None)
    monkeypatch.setattr(api_main, "EINK_EXPORT_ROOTS", [tmp_path])

    def preview_counts():
        response = client.post(
            "/eink/playlist/preview",
            json={"spec": spec, "target": "count-contract", "sample": 1},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["work_ids"] == selected_ids
        assert body["selected"] == len(selected_ids)
        assert body["available_for_delivery"] == len(available_ids)
        assert len(body["items"]) == min(1, len(selected_ids))
        if selected_ids:
            assert body["items"][0]["work_id"] == _COUNT_FIRST
            assert body["items"][0]["has_master"] is masters[0]
        return body

    before = preview_counts()
    playlist = _save_count(client, spec)
    assert playlist["resolved_count"] == before["available_for_delivery"]
    response = client.get(f"/feed/{playlist['id']}/manifest.json")
    assert response.status_code == 200, response.text
    assert [row["work_id"] for row in response.json()["items"]] == available_ids
    after = None
    for available_id in available_ids:
        params = {"after": after} if after else None
        response = client.get(f"/feed/{playlist['id']}/next", params=params)
        assert response.status_code == 200, response.text
        advertised = response.json()
        assert advertised["count"] == len(available_ids)
        assert advertised["work_id"] == available_id
        image = client.get(advertised["image_url"])
        assert image.status_code == 200, image.text
        assert image.headers["X-Work-Id"] == available_id
        after = available_id
    if not available_ids:
        _assert_empty_feed(client, playlist["id"])

    card = tmp_path / "card"
    response = client.post(
        "/eink/playlist/export",
        json={"playlist_id": playlist["id"], "path": str(card), "write": True},
    )
    assert response.status_code == 200, response.text
    written = response.json()
    assert written["selected"] == before["selected"]
    assert written["dry_run"] is False
    assert written["written"] == len(available_ids)
    omissions = len(selected_ids) - len(available_ids)
    assert written["missing_master_omissions"] == written["skipped"] == omissions
    filenames = [f"{index:03d}_{wid}.png" for index, wid in enumerate(available_ids, 1)]
    assert sorted(path.name for path in card.glob("*.png")) == filenames
    assert written["bytes_written"] == sum((card / name).stat().st_size for name in filenames)
    for filename in filenames:
        with Image.open(card / filename) as delivered:
            delivered.load()
            assert delivered.format == "PNG"
            assert delivered.size == (8, 6)
    if available_ids:
        assert written["bytes_written"] > 0
        manifest = json.loads((card / "playlist.json").read_text())
        assert manifest["count"] == len(available_ids)
        assert [row["work_id"] for row in manifest["items"]] == available_ids
    else:
        assert not (card / "playlist.json").exists()
    assert preview_counts() == before


def test_all_master_feed_serves_both_selected_images(client, archive, monkeypatch):
    _count_target(monkeypatch)
    _two_selected(archive, (True, True))
    playlist = _save_count(client, _COUNT_SPEC)

    assert playlist["resolved_count"] == 2
    seen = []
    after = None
    for _ in range(2):
        params = {"after": after} if after else None
        nxt = client.get(f"/feed/{playlist['id']}/next", params=params)
        assert nxt.status_code == 200, nxt.text
        body = nxt.json()
        image = client.get(body["image_url"].replace("http://testserver", ""))
        assert image.status_code == 200, image.text
        assert image.headers["X-Work-Id"] == body["work_id"]
        seen.append(body["work_id"])
        after = body["work_id"]
    assert seen == [_COUNT_FIRST, _COUNT_SECOND]
    assert nxt.json()["count"] == 2


@pytest.mark.parametrize(
    ("masters", "spec"),
    [((False, False), _COUNT_SPEC), ((True, False), _EMPTY_SPEC)],
    ids=["all-missing", "empty"],
)
def test_unservable_selections_keep_the_empty_feed_response(
    client, archive, monkeypatch, masters, spec
):
    """A selection with nothing to serve stays the existing empty-feed 404."""
    _count_target(monkeypatch)
    _two_selected(archive, masters)
    playlist = _save_count(client, spec)

    assert playlist["resolved_count"] == 0
    _assert_empty_feed(client, playlist["id"])


@pytest.mark.parametrize("missing", ["quality_scores", "embeddings"])
def test_preference_diverse_builder_names_missing_evidence(missing):
    supplied = {"quality_scores": {}, "embeddings": {}}
    supplied.pop(missing)
    with pytest.raises(ValueError, match="requires quality and embedding evidence"):
        _eink.build(
            [], _eink.PlaylistSpec(selection_mode="preference-diverse", limit=1), **supplied
        )
