"""Queue detail HTTP contracts: ordering, readable works, and current rating badges."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fine_art_archive.api import gates, store
from fine_art_archive.api import main as api_main
from fine_art_archive.eink import playlist as eink_playlist
from fine_art_archive.preference import build as build_preference
from fine_art_archive.preference import features_of
from fine_art_archive.preference import score as score_preference


@pytest.fixture
def queue_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    works = tmp_path / "works"
    queues = tmp_path / "queues"
    works.mkdir()
    queues.mkdir()
    monkeypatch.setattr(store, "WORKS", works)
    monkeypatch.setattr(store, "RATINGS_LOG", tmp_path / "ratings.jsonl")
    monkeypatch.setattr(api_main, "QUEUES_DIR", queues)
    store.invalidate_ratings_cache()
    try:
        with TestClient(api_main.app) as client:
            yield client, works, queues
    finally:
        store.invalidate_ratings_cache()


def _write_work(works: Path, wid: str, **fields) -> None:
    directory = works / wid
    directory.mkdir()
    (directory / "meta.json").write_text(json.dumps(fields), encoding="utf-8")


def test_file_queue_preserves_work_order_and_skips_missing(queue_env) -> None:
    client, works, queues = queue_env
    _write_work(
        works,
        "z-first",
        title="First work",
        artist={"name": "Known artist", "wikidata_q": "Q123"},
        year=1643,
        files={"variants": [{"role": "detail"}, {"role": "crop"}]},
    )
    _write_work(works, "a-last", title="Last work", artist=None, files=None)
    (queues / "curated.json").write_text(
        json.dumps(
            {
                "name": "Curated display name",
                "description": "Deliberate viewing order",
                "work_ids": ["z-first", "missing-work", "a-last"],
            }
        ),
        encoding="utf-8",
    )

    response = client.get("/queues/curated")

    assert response.status_code == 200
    assert response.json() == {
        "name": "Curated display name",
        "key": "curated",
        "description": "Deliberate viewing order",
        "total": 2,
        "works": [
            {
                "work_id": "z-first",
                "title": "First work",
                "artist_name": "Known artist",
                "artist_wikidata_q": "Q123",
                "year": 1643,
                "n_variants": 2,
                "_last_rating": None,
                "_last_quality": None,
                "_last_fit": None,
                "_n_ratings": 0,
            },
            {
                "work_id": "a-last",
                "title": "Last work",
                "artist_name": "",
                "artist_wikidata_q": "",
                "year": "",
                "n_variants": 0,
                "_last_rating": None,
                "_last_quality": None,
                "_last_fit": None,
                "_n_ratings": 0,
            },
        ],
    }


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        ({"rating": 4}, {"_last_rating": 4, "_last_quality": None, "_last_fit": None}),
        ({"quality": 5, "fit": 2}, {"_last_rating": None, "_last_quality": 5, "_last_fit": 2}),
    ],
    ids=["legacy", "two-axis"],
)
def test_queue_badges_use_latest_event_and_count_all_ratings(queue_env, latest, expected) -> None:
    client, works, queues = queue_env
    _write_work(works, "rated", title="Rated work")
    (queues / "rated.json").write_text('{"work_ids": ["rated"]}', encoding="utf-8")
    # File order differs from timestamp order; the API must expose the latest event.
    store.append_rating({"work_id": "rated", "ts": "2026-10-02", **latest})
    store.append_rating({"work_id": "rated", "ts": "2026-10-01", "rating": 1})
    store.append_rating({"work_id": "other", "ts": "2026-10-03", "rating": 3})

    response = client.get("/queues/rated")

    assert response.status_code == 200
    row = response.json()["works"][0]
    assert {key: row[key] for key in expected} == expected
    assert row["_n_ratings"] == 2


def test_dynamic_queue_uses_current_acquisitions_instead_of_same_named_file(
    queue_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, works, queues = queue_env
    for wid in ("rated-old", "unrated", "new-arrival"):
        _write_work(works, wid, title=wid)
    (queues / "autonomous-acquisitions.json").write_text(
        '{"name": "Stale file", "work_ids": ["rated-old"]}', encoding="utf-8"
    )
    rows = [
        {"work_id": "rated-old", "acquired_at": "2026-10-01"},
        {"work_id": "unrated", "acquired_at": "2026-10-02"},
    ]
    monkeypatch.setattr(store, "acquisitions_since_epoch", lambda: rows)
    store.append_rating({"work_id": "rated-old", "ts": "2026-10-02", "rating": 4})

    first = client.get("/queues/autonomous-acquisitions")
    rows.append({"work_id": "new-arrival", "acquired_at": "2026-10-03"})
    second = client.get("/queues/autonomous-acquisitions")

    assert first.status_code == second.status_code == 200
    assert [row["work_id"] for row in first.json()["works"]] == ["unrated", "rated-old"]
    body = second.json()
    assert body["key"] == "autonomous-acquisitions"
    assert body["name"] == "Everything the growth automation acquired on its own"
    assert body["total"] == 3
    assert [row["work_id"] for row in body["works"]] == ["new-arrival", "unrated", "rated-old"]


def test_empty_queue_uses_filename_and_default_description(queue_env) -> None:
    client, _, queues = queue_env
    (queues / "empty.json").write_text("{}", encoding="utf-8")

    response = client.get("/queues/empty")

    assert response.status_code == 200
    assert response.json() == {
        "name": "empty",
        "key": "empty",
        "description": "",
        "total": 0,
        "works": [],
    }


def test_unknown_queue_returns_not_found(queue_env) -> None:
    client, _, _ = queue_env

    response = client.get("/queues/unknown")

    assert response.status_code == 404
    assert response.json() == {"detail": "no queue named 'unknown'"}


def _stub_empty_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_main, "_all_gates", lambda: [])
    monkeypatch.setattr(gates, "decisions_sources", lambda: [])


def test_data_concerns_persistence_and_review_to_queue_agreement(
    queue_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, works, _ = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-a", title="Work A", artist={"name": "Artist A"})
    _write_work(works, "work-b", title="Work B", artist={"name": "Artist B"})

    r_a = client.post(
        "/works/work-a/rate",
        json={
            "quality": 8,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": ["data:wrong-artist", "data:wrong-title"],
        },
    )
    r_b = client.post(
        "/works/work-b/rate",
        json={
            "quality": 8,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": ["affect:somber"],
        },
    )
    assert r_a.status_code == 200
    assert r_b.status_code == 200

    # Reset the in-memory ratings cache to verify persistence from disk.
    store.append_rating(
        {
            "work_id": "deleted-work",
            "ts": "2026-10-01T00:00:00Z",
            "selected_reasons": ["data:wrong-date"],
        }
    )
    store.invalidate_ratings_cache()

    review = client.get("/review")
    assert review.status_code == 200
    review_body = review.json()
    assert review_body["total_blocking"] == 0
    dc = review_body["data_concerns"]
    assert dc == {
        "queue_key": "data-concerns",
        "label": "Works flagged with data concerns",
        "available": True,
        "count": 1,
        "blocking": False,
        "note": None,
    }

    queues_resp = client.get("/queues")
    assert queues_resp.status_code == 200
    picker_entry = next(q for q in queues_resp.json()["queues"] if q["key"] == dc["queue_key"])
    assert picker_entry["n_works"] == dc["count"] == 1
    assert picker_entry["available"] is True

    queue_resp = client.get(f"/queues/{dc['queue_key']}")
    assert queue_resp.status_code == 200
    queue_body = queue_resp.json()
    assert queue_body["key"] == "data-concerns"
    assert queue_body["total"] == 1
    assert [row["work_id"] for row in queue_body["works"]] == ["work-a"]
    assert queue_body["works"][0]["reasons"] == ["Wrong artist", "Wrong title"]


def test_data_concerns_partial_and_full_clearing_and_legacy_events(
    queue_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, works, _ = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-a", title="Work A")

    # Initial flagging of two data concerns.
    store.append_rating(
        {
            "work_id": "work-a",
            "ts": "2026-10-01T00:00:00Z",
            "quality": 7,
            "fit": 7,
            "selected_reasons": ["data:wrong-artist", "data:wrong-title"],
        }
    )
    # Legacy events carrying no chip information must not clear prior concerns.
    store.append_rating({"work_id": "work-a", "ts": "2026-10-02T00:00:00Z", "rating": 1})
    store.append_rating(
        {
            "work_id": "work-a",
            "ts": "2026-10-03T00:00:00Z",
            "rating": 2,
            "selected_reasons": None,
        }
    )

    store.invalidate_ratings_cache()
    after_legacy = client.get("/queues/data-concerns")
    assert after_legacy.status_code == 200
    assert after_legacy.json()["works"][0]["reasons"] == ["Wrong artist", "Wrong title"]

    # Deselecting one concern leaves only the remaining one.
    store.append_rating(
        {
            "work_id": "work-a",
            "ts": "2026-10-04T00:00:00Z",
            "quality": 7,
            "fit": 7,
            "selected_reasons": ["data:wrong-artist"],
        }
    )
    store.invalidate_ratings_cache()
    partial = client.get("/queues/data-concerns")
    assert partial.status_code == 200
    assert partial.json()["total"] == 1
    assert partial.json()["works"][0]["reasons"] == ["Wrong artist"]
    assert client.get("/review").json()["data_concerns"]["count"] == 1

    # Deselecting the remaining concern gives a measured count of zero.
    store.append_rating(
        {
            "work_id": "work-a",
            "ts": "2026-10-05T00:00:00Z",
            "quality": 7,
            "fit": 7,
            "selected_reasons": [],
        }
    )
    store.invalidate_ratings_cache()
    cleared_queue = client.get("/queues/data-concerns")
    assert cleared_queue.status_code == 200
    assert cleared_queue.json()["total"] == 0
    assert cleared_queue.json()["works"] == []

    cleared_review = client.get("/review").json()["data_concerns"]
    assert cleared_review["available"] is True
    assert cleared_review["count"] == 0
    assert cleared_review["blocking"] is False

    picker_entry = next(
        q for q in client.get("/queues").json()["queues"] if q["key"] == "data-concerns"
    )
    assert picker_entry["available"] is True
    assert picker_entry["n_works"] == 0


@pytest.mark.parametrize(
    "mode", ["directory", "invalid-utf8", "corrupt-json", "non-object-json", "stat-error"]
)
def test_unreadable_ratings_log_reports_unavailable_not_zero(
    queue_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    client, _, _ = queue_env
    _stub_empty_gates(monkeypatch)
    bad_log = tmp_path / f"bad-{mode}.jsonl"
    if mode == "directory":
        bad_log.mkdir()
    elif mode == "invalid-utf8":
        bad_log.write_bytes(b"\xff\xfe\n")
    elif mode == "corrupt-json":
        bad_log.write_text(
            '{"work_id": "work-a", "selected_reasons": ["data:wrong-artist"]}\n{bad\n'
        )
    elif mode == "non-object-json":
        bad_log.write_text('["not-an-object"]\n')
    else:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("file", encoding="utf-8")
        bad_log = blocker / "ratings.jsonl"

    monkeypatch.setattr(store, "RATINGS_LOG", bad_log)
    store.invalidate_ratings_cache()

    assert store.open_data_concerns() is None

    review = client.get("/review")
    assert review.status_code == 200
    dc = review.json()["data_concerns"]
    assert dc["queue_key"] == "data-concerns"
    assert dc["available"] is False
    assert dc["count"] is None
    assert dc["blocking"] is False
    assert dc["note"]

    picker_entry = next(
        q for q in client.get("/queues").json()["queues"] if q["key"] == "data-concerns"
    )
    assert picker_entry["available"] is False
    assert picker_entry["n_works"] is None

    queue_resp = client.get("/queues/data-concerns")
    assert queue_resp.status_code == 503
    assert queue_resp.json()["detail"]["error"] == "queue_unavailable"


def test_flagging_data_concern_leaves_preference_features_and_scores_unchanged(
    queue_env,
) -> None:
    client, works, _ = queue_env
    sidecar_a = {
        "title": "Work A",
        "artist": {"name": "Vermeer"},
        "subject": {"content_tags": [{"id": "setting:interior", "state": "confirmed"}]},
    }
    sidecar_b = {
        "title": "Work B",
        "artist": {"name": "Other"},
        "subject": {"content_tags": [{"id": "setting:outdoor", "state": "confirmed"}]},
    }
    _write_work(works, "work-a", **sidecar_a)
    _write_work(works, "work-b", **sidecar_b)

    def _snapshot() -> tuple[set[str], set[str], dict[str, float], float, float]:
        ratings = eink_playlist.load_ratings(store.RATINGS_LOG)
        sc_a = store.get_work("work-a")
        sc_b = store.get_work("work-b")
        assert sc_a is not None and sc_b is not None
        vec = build_preference(
            [(sc_a, float(ratings["work-a"]["fit"])), (sc_b, float(ratings["work-b"]["fit"]))]
        )
        return (
            features_of(sc_a),
            features_of(sc_b),
            dict(vec.weights),
            score_preference(sc_a, vec),
            score_preference(sc_b, vec),
        )

    assert (
        client.post(
            "/works/work-a/rate",
            json={"quality": 9, "fit": 9, "surface": "companion-app", "selected_reasons": []},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/works/work-b/rate",
            json={"quality": 4, "fit": 3, "surface": "companion-app", "selected_reasons": []},
        ).status_code
        == 200
    )
    before = _snapshot()

    # Flag data concerns with identical quality/fit axes.
    assert (
        client.post(
            "/works/work-a/rate",
            json={
                "quality": 9,
                "fit": 9,
                "surface": "companion-app",
                "selected_reasons": ["data:wrong-artist", "data:wrong-title"],
            },
        ).status_code
        == 200
    )
    after = _snapshot()

    assert after == before
    assert client.get("/queues/data-concerns").json()["works"][0]["reasons"] == [
        "Wrong artist",
        "Wrong title",
    ]


def test_data_concerns_http_save_partial_and_full_clearing(
    queue_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deselecting concerns via POST /works/{id}/rate clears them cleanly, even within one second."""
    client, works, _ = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-a", title="Work A")

    first = client.post(
        "/works/work-a/rate",
        json={
            "quality": 7,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": ["data:wrong-artist", "data:wrong-title"],
        },
    )
    assert first.status_code == 200
    store.invalidate_ratings_cache()
    assert client.get("/queues/data-concerns").json()["works"][0]["reasons"] == [
        "Wrong artist",
        "Wrong title",
    ]

    # Deselect one concern and save via the API.
    second = client.post(
        "/works/work-a/rate",
        json={
            "quality": 7,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": ["data:wrong-artist"],
        },
    )
    assert second.status_code == 200
    store.invalidate_ratings_cache()
    after_partial = client.get("/queues/data-concerns").json()
    assert after_partial["total"] == 1
    assert after_partial["works"][0]["reasons"] == ["Wrong artist"]
    assert client.get("/review").json()["data_concerns"]["count"] == 1

    # Deselect the remaining concern and save via the API -> measured count of zero.
    third = client.post(
        "/works/work-a/rate",
        json={
            "quality": 7,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": [],
        },
    )
    assert third.status_code == 200
    store.invalidate_ratings_cache()
    after_clear = client.get("/queues/data-concerns").json()
    assert after_clear["total"] == 0
    assert after_clear["works"] == []
    review_dc = client.get("/review").json()["data_concerns"]
    assert review_dc["available"] is True
    assert review_dc["count"] == 0
    assert review_dc["blocking"] is False


def test_data_concerns_handles_null_timestamp_and_non_string_work_id(queue_env) -> None:
    """Malformed timestamp/work_id fields inside valid JSON objects must not crash projection."""
    client, works, _ = queue_env
    _write_work(works, "work-a", title="Work A")
    store.append_rating(
        {"work_id": ["not-a-string"], "ts": None, "selected_reasons": ["data:wrong-artist"]}
    )
    store.append_rating(
        {"work_id": "work-a", "ts": None, "selected_reasons": ["data:wrong-artist"]}
    )
    store.append_rating(
        {
            "work_id": "work-a",
            "ts": "2026-10-01T00:00:00Z",
            "selected_reasons": ["data:wrong-title"],
        }
    )
    store.invalidate_ratings_cache()

    resp = client.get("/queues/data-concerns")
    assert resp.status_code == 200
    assert [row["work_id"] for row in resp.json()["works"]] == ["work-a"]
    assert resp.json()["works"][0]["reasons"] == ["Wrong title"]


def test_ui_review_link_and_picker_open_same_queue_with_reasons(
    queue_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    node = shutil.which("node")
    assert node is not None, "node is required to execute UI handlers"

    client, works, _ = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-a", title="Work A", artist={"name": "Artist A"}, year=1650)
    _write_work(works, "work-b", title="Work B", artist={"name": "Artist B"}, year=1660)

    assert (
        client.post(
            "/works/work-a/rate",
            json={
                "quality": 8,
                "fit": 7,
                "surface": "companion-app",
                "selected_reasons": ["data:wrong-artist", "data:wrong-title"],
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/works/work-b/rate",
            json={
                "quality": 8,
                "fit": 7,
                "surface": "companion-app",
                "selected_reasons": ["affect:somber"],
            },
        ).status_code
        == 200
    )
    store.invalidate_ratings_cache()

    live_review = client.get("/review").json()
    live_queues = client.get("/queues").json()
    live_queue = client.get("/queues/data-concerns").json()

    corrupt_log = tmp_path / "corrupt-ui-ratings.jsonl"
    corrupt_log.write_text("{broken\n", encoding="utf-8")
    monkeypatch.setattr(store, "RATINGS_LOG", corrupt_log)
    store.invalidate_ratings_cache()

    unavail_review = client.get("/review").json()
    unavail_queue_resp = client.get("/queues/data-concerns")
    assert unavail_queue_resp.status_code == 503
    unavail_queue_err = unavail_queue_resp.json()

    ui = api_main.UI_FILE.read_text(encoding="utf-8")
    slices = (
        ("    // ----- state -----", "    // ----- subject reviewer panel -----"),
        ("    function acqEsc(value) {", "    // ----- newly acquired:"),
        ("    const GATE_VIEW = {", "    async function loadReviewGate(name) {"),
        ("    async function loadQueueFromPicker() {", "    // Renderer factored out"),
        ("    function ratingCell(w) {", "    document.body.addEventListener("),
    )
    extracted = []
    for start, end in slices:
        s_idx = ui.index(start)
        e_idx = ui.index(end, s_idx)
        extracted.append(ui[s_idx:e_idx])
    runtime = "\n".join(extracted)

    fixtures_js = (
        f"const liveReviewPayload = {json.dumps(live_review)};\n"
        f"const liveQueuesPayload = {json.dumps(live_queues)};\n"
        f"const liveQueuePayload = {json.dumps(live_queue)};\n"
        f"const unavailReviewPayload = {json.dumps(unavail_review)};\n"
        f"const unavailQueueError = {json.dumps(unavail_queue_err)};\n"
    )

    script = (
        fixtures_js
        + r"""
const detailEl = { innerHTML: "", offsetTop: 0, classList: { add() {}, remove() {} } };
const resultsEl = { innerHTML: "" };
const toastEl = { textContent: "", classList: { add() {}, remove() {} } };
const pickerEl = {
  value: "",
  options: liveQueuesPayload.queues.map((q) => ({
    value: q.key || q.name,
    textContent: q.available === false ? `${q.name} (unavailable)` : `${q.name} (${q.n_works})`,
  })),
  appendChild(opt) { this.options.push(opt); },
};
const document = {
  body: { classList: { add() {}, remove() {} } },
  createElement: () => ({ value: "", textContent: "", title: "" }),
  getElementById: (id) => ({
    detail: detailEl,
    results: resultsEl,
    toast: toastEl,
    "queue-picker": pickerEl,
  }[id] || null),
};
const window = { scrollTo() {} };
const localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const htmx = { ajax() {} };
const openedWorks = [];
const fetchedUrls = [];
const openWork = (wid) => { openedWorks.push(wid); };
const showDetailPanel = () => detailEl;
const closeDetail = () => {};
const syncDetailQueueControls = () => {};
const ensureDossierSet = () => {};
global.setTimeout = (fn) => { fn(); return 0; };

let reviewPayload = liveReviewPayload;
let queueUnavailable = false;

global.fetch = async (url) => {
  fetchedUrls.push(url);
  if (url === "/review") return { ok: true, json: async () => reviewPayload };
  if (url === "/queues/data-concerns") {
    if (queueUnavailable) {
      return { ok: false, status: 503, json: async () => unavailQueueError };
    }
    return { ok: true, json: async () => liveQueuePayload };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};

"""
        + runtime
        + r"""

(async () => {
  await loadReview();
  const reviewHtml = detailEl.innerHTML;
  const hasReviewLink = reviewHtml.includes('openNamedQueue(&quot;data-concerns&quot;)');

  // Table mode via Review link vs picker.
  galleryMode = false;
  await openNamedQueue("data-concerns");
  const fromReviewTableHtml = resultsEl.innerHTML;
  const fromReviewQueue = [...workQueue];

  resultsEl.innerHTML = "";
  pickerEl.value = "data-concerns";
  await loadQueueFromPicker();
  const fromPickerTableHtml = resultsEl.innerHTML;
  const fromPickerQueue = [...workQueue];

  // Gallery mode also renders both reasons.
  galleryMode = true;
  renderListPayload(lastListPayload);
  const galleryHtml = resultsEl.innerHTML;

  // Unreadable ratings log renders unavailable on Review and surfaces 503 message.
  reviewPayload = unavailReviewPayload;
  queueUnavailable = true;
  await loadReview();
  const unavailableHtml = detailEl.innerHTML;
  pickerEl.value = "data-concerns";
  await loadQueueFromPicker();
  const unavailableToast = toastEl.textContent;

  console.log(JSON.stringify({
    hasReviewLink,
    fromReviewQueue,
    fromPickerQueue,
    sameHtml: fromReviewTableHtml === fromPickerTableHtml,
    tableHasBothReasons:
      fromReviewTableHtml.includes("Wrong artist") && fromReviewTableHtml.includes("Wrong title"),
    galleryHasBothReasons:
      galleryHtml.includes("Wrong artist") && galleryHtml.includes("Wrong title"),
    unavailableShowsPill:
      unavailableHtml.includes("unavailable") && !unavailableHtml.includes("Open queue"),
    unavailableToast,
    fetchedQueueUrls: fetchedUrls.filter(u => u.startsWith("/queues/")),
  }));
})();
"""
    )
    script_path = tmp_path / "ui_queue_check.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(script_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}\n{proc.stdout}"
    result = json.loads(proc.stdout.strip())
    assert result["hasReviewLink"] is True
    assert result["fromReviewQueue"] == ["work-a"]
    assert result["fromPickerQueue"] == ["work-a"]
    assert result["sameHtml"] is True
    assert result["tableHasBothReasons"] is True
    assert result["galleryHasBothReasons"] is True
    assert result["unavailableShowsPill"] is True
    assert "ratings log could not be read" in result["unavailableToast"]
    assert result["fetchedQueueUrls"] == [
        "/queues/data-concerns",
        "/queues/data-concerns",
        "/queues/data-concerns",
    ]


def test_legacy_rating_omitting_selected_reasons_preserves_data_concerns(
    queue_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Posting a rating without selected_reasons must not silently clear open data concerns."""
    client, works, _ = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-a", title="Work A")

    # Control timestamps deterministically so HTTP requests and synthetic historical
    # events replay in exact call order without needing synthetic overrides later.
    tick = 0

    def _next_ts() -> str:
        nonlocal tick
        tick += 1
        return f"2026-10-01T00:00:{tick:02d}+00:00"

    monkeypatch.setattr(api_main, "_now", _next_ts)

    flagged = client.post(
        "/works/work-a/rate",
        json={
            "quality": 7,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": ["data:wrong-artist", "data:wrong-title"],
        },
    )
    assert flagged.status_code == 200
    assert client.get("/queues/data-concerns").json()["total"] == 1

    # Supported legacy single-axis rating that omits selected_reasons must preserve concerns.
    legacy = client.post(
        "/works/work-a/rate",
        json={"rating": 1, "surface": "companion-app"},
    )
    assert legacy.status_code == 200

    store.invalidate_ratings_cache()
    assert client.get("/review").json()["data_concerns"]["count"] == 1
    picker_entry = next(
        q for q in client.get("/queues").json()["queues"] if q["key"] == "data-concerns"
    )
    assert picker_entry["n_works"] == 1
    queue_body = client.get("/queues/data-concerns").json()
    assert queue_body["total"] == 1
    assert queue_body["works"][0]["reasons"] == ["Wrong artist", "Wrong title"]
    assert flagged.json()["event"]["selected_reasons_explicit"] is True
    assert legacy.json()["event"]["selected_reasons"] is None
    assert legacy.json()["event"]["selected_reasons_explicit"] is False

    # Explicit null selected_reasons via HTTP also preserves existing concerns.
    explicit_null = client.post(
        "/works/work-a/rate",
        json={"rating": 2, "surface": "companion-app", "selected_reasons": None},
    )
    assert explicit_null.status_code == 200
    assert explicit_null.json()["event"]["selected_reasons"] is None
    assert explicit_null.json()["event"]["selected_reasons_explicit"] is False
    store.invalidate_ratings_cache()
    assert client.get("/queues/data-concerns").json()["total"] == 1

    # Two-axis rating that omits selected_reasons leaves concerns untouched.
    omitted_two_axis = client.post(
        "/works/work-a/rate",
        json={"quality": 8, "fit": 8, "surface": "companion-app"},
    )
    assert omitted_two_axis.status_code == 200
    assert omitted_two_axis.json()["event"]["selected_reasons"] is None
    assert omitted_two_axis.json()["event"]["selected_reasons_explicit"] is False
    store.invalidate_ratings_cache()
    assert client.get("/queues/data-concerns").json()["total"] == 1

    # Already-persisted historical legacy single-axis event with an empty selected_reasons
    # list (written before selected_reasons_explicit existed) preserves concerns.
    store.append_rating(
        {
            "work_id": "work-a",
            "ts": _next_ts(),
            "quality": None,
            "fit": None,
            "rating": 2,
            "reason_code": "love_it",
            "selected_reasons": [],
        }
    )
    store.invalidate_ratings_cache()
    assert client.get("/queues/data-concerns").json()["total"] == 1

    # Explicit empty selected_reasons on a new single-axis HTTP rating clears concerns.
    cleared_legacy = client.post(
        "/works/work-a/rate",
        json={
            "rating": 1,
            "surface": "companion-app",
            "selected_reasons": [],
        },
    )
    assert cleared_legacy.status_code == 200
    assert cleared_legacy.json()["event"]["selected_reasons"] == []
    assert cleared_legacy.json()["event"]["selected_reasons_explicit"] is True
    store.invalidate_ratings_cache()
    assert client.get("/queues/data-concerns").json()["total"] == 0
    assert client.get("/review").json()["data_concerns"]["count"] == 0

    # Re-flag and verify explicit empty selected_reasons on a two-axis HTTP rating clears.
    reflagged = client.post(
        "/works/work-a/rate",
        json={
            "quality": 7,
            "fit": 7,
            "surface": "companion-app",
            "selected_reasons": ["data:wrong-date"],
        },
    )
    assert reflagged.status_code == 200
    assert client.get("/queues/data-concerns").json()["total"] == 1

    cleared_two_axis = client.post(
        "/works/work-a/rate",
        json={
            "quality": 8,
            "fit": 8,
            "surface": "companion-app",
            "selected_reasons": [],
        },
    )
    assert cleared_two_axis.status_code == 200
    assert cleared_two_axis.json()["event"]["selected_reasons"] == []
    assert cleared_two_axis.json()["event"]["selected_reasons_explicit"] is True
    store.invalidate_ratings_cache()
    assert client.get("/queues/data-concerns").json()["total"] == 0
    assert client.get("/review").json()["data_concerns"]["count"] == 0


@pytest.mark.parametrize("mode", ["corrupt-json", "invalid-utf8", "non-object-json", "directory"])
def test_malformed_flagged_sidecar_does_not_break_review_or_queues(
    queue_env, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """One malformed flagged sidecar must not 500 GET /review, /queues, or /queues/data-concerns."""
    client, works, queues_dir = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-good", title="Good Work", artist={"name": "Artist Good"})
    _write_work(works, "work-bad", title="Bad Work", artist={"name": "Artist Bad"})

    assert (
        client.post(
            "/works/work-good/rate",
            json={
                "quality": 8,
                "fit": 7,
                "surface": "companion-app",
                "selected_reasons": ["data:wrong-title"],
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/works/work-bad/rate",
            json={
                "quality": 6,
                "fit": 5,
                "surface": "companion-app",
                "selected_reasons": ["data:wrong-artist"],
            },
        ).status_code
        == 200
    )

    bad_meta = works / "work-bad" / "meta.json"
    if mode == "corrupt-json":
        bad_meta.write_text("{truncated json", encoding="utf-8")
    elif mode == "invalid-utf8":
        bad_meta.write_bytes(b"\xff\xfe\x00")
    elif mode == "non-object-json":
        bad_meta.write_text('["not-a-dict"]', encoding="utf-8")
    else:
        bad_meta.unlink()
        bad_meta.mkdir()

    # Also ensure a file-backed queue referencing the malformed sidecar stays healthy.
    (queues_dir / "mixed.json").write_text(
        json.dumps({"name": "Mixed", "work_ids": ["work-good", "work-bad"]}),
        encoding="utf-8",
    )
    store.invalidate_ratings_cache()

    review_resp = client.get("/review")
    assert review_resp.status_code == 200
    dc = review_resp.json()["data_concerns"]
    assert dc["available"] is True
    assert dc["count"] == 1
    assert dc["blocking"] is False
    assert dc["note"] == "1 flagged sidecar could not be read"

    queues_resp = client.get("/queues")
    assert queues_resp.status_code == 200
    picker_entry = next(q for q in queues_resp.json()["queues"] if q["key"] == "data-concerns")
    assert picker_entry["available"] is True
    assert picker_entry["n_works"] == 1

    dc_queue_resp = client.get("/queues/data-concerns")
    assert dc_queue_resp.status_code == 200
    dc_body = dc_queue_resp.json()
    assert dc_body["total"] == 1
    assert [row["work_id"] for row in dc_body["works"]] == ["work-good"]
    assert dc_body["works"][0]["reasons"] == ["Wrong title"]

    mixed_resp = client.get("/queues/mixed")
    assert mixed_resp.status_code == 200
    assert [row["work_id"] for row in mixed_resp.json()["works"]] == ["work-good"]


def test_malformed_work_id_in_ratings_log_does_not_break_review_or_queues(
    queue_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path-escaping work_id in ratings_log.jsonl must not 500 /review or /queues."""
    client, works, _ = queue_env
    _stub_empty_gates(monkeypatch)
    _write_work(works, "work-good", title="Good Work")

    store.append_rating(
        {
            "work_id": "../escape",
            "ts": "2026-10-01T00:00:00Z",
            "selected_reasons": ["data:wrong-file"],
        }
    )
    store.append_rating(
        {
            "work_id": "work-good",
            "ts": "2026-10-02T00:00:00Z",
            "selected_reasons": ["data:wrong-title"],
        }
    )
    store.invalidate_ratings_cache()

    assert client.get("/review").status_code == 200
    assert client.get("/queues").status_code == 200
    dc_resp = client.get("/queues/data-concerns")
    assert dc_resp.status_code == 200
    assert [row["work_id"] for row in dc_resp.json()["works"]] == ["work-good"]


@pytest.mark.parametrize(
    "payload",
    [
        {"work_id": "work-shape", "title": "Non-dict artist", "artist": "Plain String"},
        {"work_id": "work-shape", "title": "Non-dict files", "files": ["unexpected"]},
        {
            "work_id": "work-shape",
            "title": "Non-list variants",
            "files": {"variants": "not-a-list"},
        },
    ],
    ids=["non-dict-artist", "non-dict-files", "non-list-variants"],
)
def test_queue_handles_non_standard_sidecar_field_shapes(
    queue_env, monkeypatch: pytest.MonkeyPatch, payload: dict
) -> None:
    """Sidecars with non-dict artist/files or non-list variants must not 500 /queues/{name}."""
    client, works, queues_dir = queue_env
    _stub_empty_gates(monkeypatch)
    d = works / "work-shape"
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps(payload), encoding="utf-8")

    (queues_dir / "shapes.json").write_text(
        json.dumps({"name": "Shapes", "work_ids": ["work-shape"]}),
        encoding="utf-8",
    )
    assert (
        client.post(
            "/works/work-shape/rate",
            json={
                "quality": 7,
                "fit": 7,
                "surface": "companion-app",
                "selected_reasons": ["data:wrong-title"],
            },
        ).status_code
        == 200
    )

    for url in ("/queues/data-concerns", "/queues/shapes"):
        resp = client.get(url)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        row = body["works"][0]
        assert row["work_id"] == "work-shape"
        assert row["artist_name"] == ""
        assert row["artist_wikidata_q"] == ""
        assert row["n_variants"] == 0
