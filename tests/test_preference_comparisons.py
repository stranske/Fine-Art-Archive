"""Pairwise preference API — Bradley-Terry rankings from forced picks."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fine_art_archive.api import main, store
from fine_art_archive.preference.bradley_terry import recommended_comparisons

FOUR = (
    "aaaa0001-compare-work-one",
    "bbbb0002-compare-work-two",
    "cccc0003-compare-work-three",
    "dddd0004-compare-work-four",
)


def _sidecar(work_id: str) -> dict:
    return {
        "work_id": work_id,
        "schema_version": "1.0",
        "artist": {"name": "Test Artist"},
        "title": work_id.split("-", 1)[1],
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


def _stage_compare_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    works_dir = tmp_path / "works"
    works_dir.mkdir(parents=True, exist_ok=True)
    for wid in FOUR:
        d = works_dir / wid
        d.mkdir()
        (d / "meta.json").write_text(json.dumps(_sidecar(wid)), encoding="utf-8")

    comparisons = tmp_path / "preference_comparisons.jsonl"
    monkeypatch.setattr(store, "WORKS", works_dir)
    monkeypatch.setattr(main, "PREFERENCE_COMPARISONS", comparisons)
    monkeypatch.setattr(
        main, "LEGACY_PREFERENCE_COMPARISONS", tmp_path / "legacy_preference_comparisons.jsonl"
    )
    monkeypatch.setattr(main, "LEGACY_RATINGS_LOG", tmp_path / "legacy_ratings_log.jsonl")
    main._sidecars_cache = None
    return comparisons


@pytest.fixture
def compare_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = _stage_compare_tree(tmp_path, monkeypatch)
    yield path
    main._sidecars_cache = None


@pytest.fixture
def client(compare_archive: Path) -> TestClient:
    return TestClient(main.app)


def _qs(work_ids: tuple[str, ...] | list[str]) -> str:
    return "&".join(f"work_id={wid}" for wid in work_ids)


def _pick(client: TestClient, winner: str, loser: str) -> int:
    return client.post(
        "/preference/comparisons", json={"winner": winner, "loser": loser}
    ).status_code


def _ranking(client: TestClient, work_ids: tuple[str, ...] = FOUR) -> list[str]:
    body = client.get("/preference/comparisons/summary?" + _qs(work_ids)).json()
    return [row["work_id"] for row in body["ranking"]]


def _ranking_strengths(client: TestClient, work_ids: tuple[str, ...] = FOUR) -> list[float]:
    body = client.get("/preference/comparisons/summary?" + _qs(work_ids)).json()
    return [float(row["strength"]) for row in body["ranking"]]


def test_ranking_follows_the_picks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c, d = FOUR

    _stage_compare_tree(tmp_path / "forward", monkeypatch)
    client = TestClient(main.app)
    for winner, loser in ((a, b), (b, c), (c, d)):
        assert _pick(client, winner, loser) == 200
    assert _ranking(client) == [a, b, c, d]
    forward_strengths = _ranking_strengths(client)
    assert forward_strengths == sorted(forward_strengths, reverse=True)
    assert forward_strengths[0] > forward_strengths[-1]

    _stage_compare_tree(tmp_path / "reverse", monkeypatch)
    client = TestClient(main.app)
    for winner, loser in ((d, c), (c, b), (b, a)):
        assert _pick(client, winner, loser) == 200
    assert _ranking(client) == [d, c, b, a]
    reverse_strengths = _ranking_strengths(client)
    assert reverse_strengths == sorted(reverse_strengths, reverse=True)
    assert reverse_strengths[0] > reverse_strengths[-1]


def test_unlinked_groups_are_not_ranked_together(client: TestClient) -> None:
    a, b, c, d = FOUR
    assert _pick(client, a, b) == 200
    assert _pick(client, c, d) == 200
    body = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    assert body["comparable"] is False
    assert any("disconnected" in note for note in body["notes"])


def test_stored_pick_appends_winner_and_loser(client: TestClient, compare_archive: Path) -> None:
    a, b = FOUR[0], FOUR[1]
    assert _pick(client, a, b) == 200
    line = compare_archive.read_text(encoding="utf-8").strip().splitlines()[-1]
    row = json.loads(line)
    assert row["winner"] == a
    assert row["loser"] == b
    assert "ts" in row


def test_append_preserves_existing_record_without_trailing_newline(
    client: TestClient, compare_archive: Path
) -> None:
    """Appending to a JSONL file missing a final newline must not fuse two records."""
    a, b, c = FOUR[0], FOUR[1], FOUR[2]
    compare_archive.write_text(
        json.dumps({"ts": "2026-08-09T00:00:00+00:00", "winner": a, "loser": b}),
        encoding="utf-8",
    )
    before = client.get("/preference/comparisons/next?" + _qs((a, b, c))).json()
    assert before["comparisons_done"] == 1

    assert _pick(client, b, c) == 200

    raw = compare_archive.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    rows = [json.loads(line) for line in raw.splitlines()]
    assert len(rows) == 2
    assert (rows[0]["winner"], rows[0]["loser"]) == (a, b)
    assert (rows[1]["winner"], rows[1]["loser"]) == (b, c)

    after = client.get("/preference/comparisons/next?" + _qs((a, b, c))).json()
    assert after["comparisons_done"] == 2
    assert _ranking(client, (a, b, c)) == [a, b, c]


def test_malformed_jsonl_lines_are_ignored_when_loading_pairs(
    compare_archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Corrupt or incomplete JSONL rows must log a warning without breaking valid rows."""
    a, b, c, d = FOUR
    compare_archive.write_text(
        json.dumps({"ts": "t0", "winner": a, "loser": b}) + "\n"
        "not-json\n"
        '{"winner":"only-one-key"}\n'
        '["not", "a", "dict"]\n'
        + json.dumps({"ts": "t-bad", "winner": [], "loser": a})
        + "\n"
        + json.dumps({"ts": "t1", "winner": b, "loser": c})
        + "\n"
        + json.dumps({"ts": "t2", "winner": c, "loser": d})
        + "\n",
        encoding="utf-8",
    )
    main._sidecars_cache = None
    client = TestClient(main.app)
    with caplog.at_level(logging.WARNING, logger="fine_art_archive.api.main"):
        next_resp = client.get("/preference/comparisons/next?" + _qs(FOUR))
        assert next_resp.status_code == 200
        assert next_resp.json()["comparisons_done"] == 3
    warning_messages = [
        rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING
    ]
    for bad_lineno in (2, 3, 4, 5):
        assert any(
            f"{compare_archive}:{bad_lineno}" in msg for msg in warning_messages
        ), f"missing warning for line {bad_lineno}: {warning_messages}"

    assert _ranking(client) == [a, b, c, d]
    body = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    assert body["comparable"] is True


def test_unpicked_candidate_and_empty_history_are_not_comparable(client: TestClient) -> None:
    """Summary must report comparable=False unless every candidate is in one component."""
    a, b, c, _d = FOUR

    empty_two = client.get("/preference/comparisons/summary?" + _qs((a, b))).json()
    assert empty_two["comparable"] is False
    assert any("disconnected" in note for note in empty_two["notes"])
    assert any(a in note and b in note for note in empty_two["notes"])

    single = client.get("/preference/comparisons/summary?" + _qs((a,))).json()
    assert single["comparable"] is True

    assert _pick(client, a, b) == 200
    with_unpicked = client.get("/preference/comparisons/summary?" + _qs((a, b, c))).json()
    assert with_unpicked["comparable"] is False
    assert any(c in note for note in with_unpicked["notes"])
    assert any("disconnected" in note for note in with_unpicked["notes"])


def test_get_routes_validate_deduplicate_and_scope_history(client: TestClient) -> None:
    """GET /next and /summary validate work IDs, deduplicate params, and scope comparisons."""
    a, b, c, d = FOUR
    unknown = "zzzz9999-not-a-work"

    for route in ("/preference/comparisons/next", "/preference/comparisons/summary"):
        resp = client.get(f"{route}?work_id={a}&work_id={unknown}")
        assert resp.status_code == 404
        assert unknown in resp.json()["detail"]

    assert _pick(client, a, b) == 200
    assert _pick(client, c, d) == 200

    next_scoped = client.get("/preference/comparisons/next?" + _qs((a, b, a))).json()
    assert next_scoped["comparisons_done"] == 1
    assert next_scoped["recommended"] == recommended_comparisons(2)
    assert next_scoped["pair"] is None

    summary_scoped = client.get("/preference/comparisons/summary?" + _qs((a, b, a))).json()
    assert [row["work_id"] for row in summary_scoped["ranking"]] == [a, b]
    assert summary_scoped["comparable"] is True


def test_bad_picks_are_refused(client: TestClient) -> None:
    a = FOUR[0]
    same = client.post("/preference/comparisons", json={"winner": a, "loser": a})
    assert same.status_code == 400
    assert "differ" in same.json()["detail"].lower()
    unknown = "zzzz9999-not-a-work"
    missing = client.post(
        "/preference/comparisons",
        json={"winner": a, "loser": unknown},
    )
    assert missing.status_code == 404
    assert unknown in missing.json()["detail"]


def test_next_pair_endpoint(client: TestClient) -> None:
    body = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    assert body["pair"] is not None
    assert body["comparisons_done"] == 0
    assert body["recommended"] >= 1


def test_next_pair_null_when_every_pair_was_asked(client: TestClient) -> None:
    a, b, c, d = FOUR
    all_pairs = ((a, b), (a, c), (a, d), (b, c), (b, d), (c, d))
    for winner, loser in all_pairs:
        assert _pick(client, winner, loser) == 200
    body = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    assert body["pair"] is None
    assert body["comparisons_done"] == len(all_pairs)


def test_post_storage_swap_inverts_ranking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deliberate-break guard: swapping winner/loser when storing reverses ranking."""
    real_append = main._append_preference_comparison_event

    def swapped_append(event: dict) -> None:
        real_append(
            {
                "ts": event["ts"],
                "winner": event["loser"],
                "loser": event["winner"],
            }
        )

    monkeypatch.setattr(main, "_append_preference_comparison_event", swapped_append)
    a, b, c, d = FOUR
    for winner, loser in ((a, b), (b, c), (c, d)):
        assert _pick(client, winner, loser) == 200
    assert _ranking(client) == [d, c, b, a]


def test_ranking_follows_the_picks_fails_when_storage_swaps_winner_loser(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deliberate break: same forward chain as test_ranking_follows_the_picks must not pass."""
    real_append = main._append_preference_comparison_event

    def swapped_append(event: dict) -> None:
        real_append(
            {
                "ts": event["ts"],
                "winner": event["loser"],
                "loser": event["winner"],
            }
        )

    monkeypatch.setattr(main, "_append_preference_comparison_event", swapped_append)
    a, b, c, d = FOUR
    for winner, loser in ((a, b), (b, c), (c, d)):
        assert _pick(client, winner, loser) == 200
    with pytest.raises(AssertionError):
        assert _ranking(client) == [a, b, c, d]


def test_swapped_winner_loser_storage_inverts_ranking(
    client: TestClient, compare_archive: Path
) -> None:
    """Deliberate-break guard: inverted JSONL picks reverse the ranked order."""
    a, b, c, d = FOUR
    rows = []
    for winner, loser in ((a, b), (b, c), (c, d)):
        rows.append(
            json.dumps(
                {
                    "ts": "2026-08-09T00:00:00+00:00",
                    "winner": loser,
                    "loser": winner,
                }
            )
        )
    compare_archive.write_text("\n".join(rows) + "\n", encoding="utf-8")
    assert _ranking(client) == [d, c, b, a]


def test_picks_survive_a_restart(client: TestClient, compare_archive: Path) -> None:
    a, b, c, d = FOUR
    for winner, loser in ((a, b), (b, c), (c, d)):
        assert _pick(client, winner, loser) == 200
    assert compare_archive.read_text(encoding="utf-8").count("\n") == 3

    later = TestClient(main.app)
    assert _ranking(later) == [a, b, c, d]
    next_after_restart = later.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    assert next_after_restart["comparisons_done"] == 3
    summary_after_restart = later.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    assert summary_after_restart["comparable"] is True


def test_compare_panel_wires_companion_to_preference_routes() -> None:
    """C9 companion surface must call the preference API and warn on unlinked groups."""
    page = (
        Path(__file__).resolve().parents[1] / "src" / "fine_art_archive" / "ui" / "index.html"
    ).read_text(encoding="utf-8")
    assert 'id="compare-link"' in page
    assert "loadCompare()" in page
    assert "compareCandidateIds()" in page
    assert "workQueue.length" in page and "lastListPayload" in page
    assert "/preference/comparisons/next" in page
    assert "/preference/comparisons/summary" in page
    assert 'fetch("/preference/comparisons"' in page
    assert "sum.comparable" in page
    assert "cannot be ranked against each other yet" in page


def _run_compare_panel_in_node(
    tmp_path: Path,
    work_ids: list[str],
    next_payloads: list[dict[str, Any]],
    summary_payloads: list[dict[str, Any]],
    *,
    pick_after_load: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Execute the real Compare panel JS from index.html in Node and return rendered state."""
    node = shutil.which("node")
    assert node is not None, "node is required to execute companion UI handlers"

    ui = main.UI_FILE.read_text(encoding="utf-8")
    start_marker = "    // ----- pairwise compare: forced choice when absolute ratings tie -----"
    end_marker = "    // ----- newly acquired: LOOK at the picture, not at a 68 px icon -----"
    s_idx = ui.index(start_marker)
    e_idx = ui.index(end_marker, s_idx)
    compare_js = ui[s_idx:e_idx]

    script = (
        "const workQueue = "
        + json.dumps(work_ids)
        + ";\n"
        + "const lastListPayload = null;\n"
        + "const nextPayloads = "
        + json.dumps(next_payloads)
        + ";\n"
        + "const summaryPayloads = "
        + json.dumps(summary_payloads)
        + ";\n"
        + "const pickAfterLoad = "
        + json.dumps(list(pick_after_load) if pick_after_load is not None else None)
        + ";\n"
        + """
let nextIdx = 0;
let sumIdx = 0;
const posts = [];
const toasts = [];
const det = {
  innerHTML: "",
  classList: { contains: (name) => name === "open" },
};
function showDetailPanel() { return det; }
function toast(msg) { toasts.push(msg); }
const document = { getElementById: (id) => (id === "detail" ? det : null) };
async function fetch(url, opts) {
  if (url.startsWith("/preference/comparisons/next?")) {
    const payload = nextPayloads[Math.min(nextIdx++, nextPayloads.length - 1)];
    return { ok: true, status: 200, json: async () => payload };
  }
  if (url.startsWith("/preference/comparisons/summary?")) {
    const payload = summaryPayloads[Math.min(sumIdx++, summaryPayloads.length - 1)];
    return { ok: true, status: 200, json: async () => payload };
  }
  if (url === "/preference/comparisons" && opts && opts.method === "POST") {
    const body = JSON.parse(opts.body);
    posts.push(body);
    return { ok: true, status: 200, json: async () => body };
  }
  throw new Error("unexpected fetch: " + url);
}
"""
        + compare_js
        + """
(async () => {
  await loadCompare();
  const initialHtml = det.innerHTML;
  let afterPickHtml = null;
  if (pickAfterLoad) {
    await comparePick(pickAfterLoad[0], pickAfterLoad[1]);
    afterPickHtml = det.innerHTML;
  }
  process.stdout.write(JSON.stringify({ html: initialHtml, afterPickHtml, posts, toasts }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    )
    script_path = tmp_path / "render_compare.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [node, str(script_path)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}\n{proc.stdout}"
    return dict(json.loads(proc.stdout))


def _render_compare_panel_in_node(
    tmp_path: Path,
    work_ids: list[str],
    next_payload: dict[str, Any],
    summary_payload: dict[str, Any],
) -> str:
    result = _run_compare_panel_in_node(tmp_path, work_ids, [next_payload], [summary_payload])
    return str(result["html"])


def test_compare_panel_surfaces_unmigrated_and_coexisting_history_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare UI must prominently warn when checkout comparison history is excluded."""
    ws_comparisons = _stage_compare_tree(tmp_path, monkeypatch)
    legacy_checkout = tmp_path / "checkout<tag>" / "data" / "preference_comparisons.jsonl"
    legacy_checkout.parent.mkdir(parents=True)
    a, b, c, d = FOUR
    legacy_checkout.write_text(
        json.dumps({"ts": "t1", "winner": a, "loser": b}) + "\n",
        encoding="utf-8",
    )
    legacy_before = legacy_checkout.read_bytes()
    monkeypatch.setattr(main, "LEGACY_PREFERENCE_COMPARISONS", legacy_checkout)

    client = TestClient(main.app)
    unmigrated_next = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    unmigrated_sum = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    assert unmigrated_next["comparisons_done"] == 0
    assert unmigrated_next["conflict"]["kind"] == "unmigrated_checkout_history"

    # Submitting a pick writes to the workspace file and transitions the conflict to coexisting.
    picked_pair = unmigrated_next["pair"]
    assert picked_pair is not None and len(picked_pair) == 2
    assert _pick(client, picked_pair[0], picked_pair[1]) == 200
    assert ws_comparisons.is_file()
    assert legacy_checkout.read_bytes() == legacy_before

    coexisting_next = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    coexisting_sum = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    assert coexisting_next["comparisons_done"] == 1
    assert coexisting_next["conflict"]["kind"] == "coexisting_checkout_history"

    # Exercise loadCompare() -> comparePick() -> re-rendered renderComparePanel() in Node.
    flow = _run_compare_panel_in_node(
        tmp_path,
        list(FOUR),
        [unmigrated_next, coexisting_next],
        [unmigrated_sum, coexisting_sum],
        pick_after_load=(picked_pair[0], picked_pair[1]),
    )
    html_unmigrated = str(flow["html"])
    assert "compare-conflict-banner" in html_unmigrated
    assert "Prior comparison picks in the checkout history are not loaded here." in html_unmigrated
    assert "0 comparisons recorded in active history" in html_unmigrated
    assert html_unmigrated.index("compare-conflict-banner") < html_unmigrated.index(
        "0 comparisons recorded in active history"
    )
    assert html_unmigrated.index("compare-conflict-banner") < html_unmigrated.index(
        "Prefer this one"
    )
    assert "checkout&lt;tag&gt;" in html_unmigrated
    assert "<tag>" not in html_unmigrated
    assert str(ws_comparisons) in html_unmigrated
    assert "FAA_PREFERENCE_COMPARISONS" in html_unmigrated
    assert "1 record" in html_unmigrated

    assert flow["posts"] == [{"winner": picked_pair[0], "loser": picked_pair[1]}]
    assert flow["toasts"] == ["saved"]
    html_coexisting = str(flow["afterPickHtml"])
    assert "compare-conflict-banner" in html_coexisting
    assert "Competing checkout comparison history is excluded." in html_coexisting
    assert "1 comparison recorded in active history" in html_coexisting
    assert str(ws_comparisons) in html_coexisting
    assert "FAA_PREFERENCE_COMPARISONS" in html_coexisting

    # Fallback paths: summary-only conflict, null record count, plural records, and message-only.
    sum_only_html = _render_compare_panel_in_node(
        tmp_path,
        list(FOUR),
        {**coexisting_next, "conflict": None},
        {
            **coexisting_sum,
            "conflict": {
                **coexisting_sum["conflict"],
                "competing_records": None,
            },
        },
    )
    assert "compare-conflict-banner" in sum_only_html
    assert "(existing records)" in sum_only_html

    plural_html = _render_compare_panel_in_node(
        tmp_path,
        list(FOUR),
        {
            **unmigrated_next,
            "conflict": {
                **unmigrated_next["conflict"],
                "competing_records": 2,
            },
        },
        unmigrated_sum,
    )
    assert "(2 records)" in plural_html

    message_only_html = _render_compare_panel_in_node(
        tmp_path,
        list(FOUR),
        {
            **unmigrated_next,
            "conflict": {"message": "Excluded <script>alert(1)</script> checkout history."},
        },
        {**unmigrated_sum, "conflict": None},
    )
    assert "compare-conflict-banner" in message_only_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in message_only_html
    assert "<script>" not in message_only_html

    # Without a conflict, no conflict banner or active-history qualifier is shown.
    legacy_checkout.unlink()
    clean_next = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    clean_sum = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    assert clean_next["conflict"] is None

    html_clean = _render_compare_panel_in_node(tmp_path, list(FOUR), clean_next, clean_sum)
    assert "compare-conflict-banner" not in html_clean
    assert "in active history" not in html_clean


def test_coexisting_checkout_and_workspace_histories_surface_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Workspace history wins without merging/double-counting or deleting checkout picks."""
    ws_comparisons = _stage_compare_tree(tmp_path, monkeypatch)
    legacy_checkout = tmp_path / "checkout" / "data" / "preference_comparisons.jsonl"
    legacy_checkout.parent.mkdir(parents=True)
    monkeypatch.setattr(main, "LEGACY_PREFERENCE_COMPARISONS", legacy_checkout)

    a, b, c, d = FOUR
    ws_comparisons.write_text(
        "\n".join(
            [
                json.dumps({"ts": "t1", "winner": a, "loser": b}),
                json.dumps({"ts": "t2", "winner": b, "loser": c}),
                json.dumps({"ts": "t3", "winner": c, "loser": d}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    legacy_checkout.write_text(
        "\n".join(
            [
                json.dumps({"ts": "t1", "winner": a, "loser": b}),
                json.dumps({"ts": "t9", "winner": d, "loser": a}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    legacy_before = legacy_checkout.read_bytes()

    client = TestClient(main.app)
    with caplog.at_level(logging.WARNING, logger="fine_art_archive.api.main"):
        next_body = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
        summary_body = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
        health_body = client.get("/healthz").json()

    # Workspace wins: only its 3 picks count (never 5 or 4).
    assert next_body["comparisons_done"] == 3
    assert [row["work_id"] for row in summary_body["ranking"]] == [a, b, c, d]
    assert summary_body["comparable"] is True

    conflict = next_body["conflict"]
    assert conflict is not None
    assert conflict["kind"] == "coexisting_checkout_history"
    assert conflict["winner"] == "active"
    assert conflict["active_path"] == str(ws_comparisons)
    assert conflict["competing_path"] == str(legacy_checkout)
    assert conflict["active_records"] == 3
    assert conflict["competing_records"] == 2
    assert summary_body["conflict"] == conflict
    assert any(str(legacy_checkout) in note for note in summary_body["notes"])
    assert any(
        str(legacy_checkout) in rec.getMessage() and str(ws_comparisons) in rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
    )
    assert conflict in health_body["history_conflicts"]

    # New writes append to the active workspace file; checkout file stays byte-identical.
    assert _pick(client, a, d) == 200
    assert len(ws_comparisons.read_text(encoding="utf-8").splitlines()) == 4
    assert legacy_checkout.read_bytes() == legacy_before


def test_unmigrated_checkout_history_is_surfaced_without_silent_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When only the legacy checkout file exists, workspace stays active and conflict is surfaced."""
    ws_comparisons = _stage_compare_tree(tmp_path, monkeypatch)
    legacy_checkout = tmp_path / "checkout" / "data" / "preference_comparisons.jsonl"
    legacy_checkout.parent.mkdir(parents=True)
    a, b, _c, _d = FOUR
    legacy_checkout.write_text(
        json.dumps({"ts": "t1", "winner": a, "loser": b}) + "\n",
        encoding="utf-8",
    )
    legacy_before = legacy_checkout.read_bytes()
    monkeypatch.setattr(main, "LEGACY_PREFERENCE_COMPARISONS", legacy_checkout)

    client = TestClient(main.app)
    next_body = client.get("/preference/comparisons/next?" + _qs(FOUR)).json()
    summary_body = client.get("/preference/comparisons/summary?" + _qs(FOUR)).json()
    health_body = client.get("/healthz").json()

    assert not ws_comparisons.exists()
    assert next_body["comparisons_done"] == 0
    assert next_body["conflict"] is not None
    assert next_body["conflict"]["kind"] == "unmigrated_checkout_history"
    assert next_body["conflict"]["competing_records"] == 1
    assert summary_body["conflict"] == next_body["conflict"]
    assert any(str(legacy_checkout) in note for note in summary_body["notes"])
    assert next_body["conflict"] in health_body["history_conflicts"]
    assert legacy_checkout.read_bytes() == legacy_before


def test_explicit_override_targeting_legacy_checkout_has_no_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pointing PREFERENCE_COMPARISONS directly at the legacy file must not self-conflict."""
    legacy_checkout = _stage_compare_tree(tmp_path, monkeypatch)
    a, b, _c, _d = FOUR
    legacy_checkout.write_text(
        json.dumps({"ts": "t1", "winner": a, "loser": b}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(main, "LEGACY_PREFERENCE_COMPARISONS", legacy_checkout)

    client = TestClient(main.app)
    next_body = client.get("/preference/comparisons/next?" + _qs((a, b))).json()
    health_body = client.get("/healthz").json()

    assert next_body["comparisons_done"] == 1
    assert next_body["conflict"] is None
    assert health_body["history_conflicts"] == []


def test_fresh_process_workspace_repeated_winner_connectivity_and_restart(tmp_path: Path) -> None:
    """Fresh process with only FAA_WORKSPACE ranks repeated winner first and persists across restart."""
    repo_root = Path(__file__).resolve().parents[1]
    home = tmp_path / "home"
    works_dir = home / "Library" / "CloudStorage" / "Dropbox" / "Pictures" / "Art" / "works"
    works_dir.mkdir(parents=True)
    for wid in FOUR:
        d_dir = works_dir / wid
        d_dir.mkdir()
        (d_dir / "meta.json").write_text(json.dumps(_sidecar(wid)), encoding="utf-8")

    workspace = tmp_path / "workspace"
    ws_data = workspace / "data"
    ws_data.mkdir(parents=True)
    a, b, c, d = FOUR
    comparisons_path = ws_data / "pairwise_comparisons.jsonl"
    comparisons_path.write_text(
        "\n".join(
            [
                json.dumps({"ts": "2026-08-10T00:00:00+00:00", "winner": a, "loser": b}),
                json.dumps({"ts": "2026-08-10T00:01:00+00:00", "winner": a, "loser": b}),
                json.dumps({"ts": "2026-08-10T00:02:00+00:00", "winner": a, "loser": c}),
                json.dumps(
                    {"ts": "2026-08-10T00:03:00+00:00", "winner": "zzzz9999-other", "loser": a}
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    env = {k: v for k, v in os.environ.items() if not k.startswith("FAA_")}
    src_path = str(repo_root / "src")
    env["PYTHONPATH"] = (
        f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    )
    env["HOME"] = str(home)
    env["FAA_WORKSPACE"] = str(workspace)

    qs_three = _qs((a, b, c))
    qs_four = _qs(FOUR)

    proc1 = subprocess.run(
        [
            sys.executable,
            "-c",
            f"""
import json
from fastapi.testclient import TestClient
from fine_art_archive.api import main

client = TestClient(main.app)
next_three = client.get("/preference/comparisons/next?{qs_three}").json()
sum_three = client.get("/preference/comparisons/summary?{qs_three}").json()
sum_four = client.get("/preference/comparisons/summary?{qs_four}").json()
post_res = client.post("/preference/comparisons", json={{"winner": "{c}", "loser": "{d}"}})
print(json.dumps({{
    "next_three": next_three,
    "sum_three": sum_three,
    "sum_four": sum_four,
    "post_status": post_res.status_code,
}}))
""",
        ],
        cwd=str(repo_root),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc1.returncode == 0, proc1.stdout + proc1.stderr
    p1 = json.loads(proc1.stdout)
    assert p1["next_three"]["comparisons_done"] == 3
    assert p1["sum_three"]["comparable"] is True
    assert p1["sum_three"]["ranking"][0]["work_id"] == a
    assert p1["sum_four"]["comparable"] is False
    assert p1["sum_four"]["ranking"][0]["work_id"] == a
    assert p1["post_status"] == 200

    proc2 = subprocess.run(
        [
            sys.executable,
            "-c",
            f"""
import json
from fastapi.testclient import TestClient
from fine_art_archive.api import main

client = TestClient(main.app)
print(json.dumps({{
    "next_four": client.get("/preference/comparisons/next?{qs_four}").json(),
    "sum_four": client.get("/preference/comparisons/summary?{qs_four}").json(),
}}))
""",
        ],
        cwd=str(repo_root),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    p2 = json.loads(proc2.stdout)
    assert p2["next_four"]["comparisons_done"] == 4
    assert p2["sum_four"]["comparable"] is True
    assert p2["sum_four"]["ranking"][0]["work_id"] == a
