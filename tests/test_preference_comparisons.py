"""Pairwise preference API — Bradley-Terry rankings from forced picks."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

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
