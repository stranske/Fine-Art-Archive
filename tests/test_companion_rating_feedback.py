"""Node-driven tests: Q·F badges survive list/gallery redraws after submitRating."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _extract_rating_feedback_runtime() -> str:
    from fine_art_archive.api.main import UI_FILE

    ui = UI_FILE.read_text(encoding="utf-8")
    slices = (
        ("    // ----- rating submit -----", "    // ----- subject reviewer panel -----"),
        ("    // ----- helpers -----", "    function dbg(where, info) {"),
        ("    function acqEsc(value) {", "    // ----- newly acquired:"),
        ("    async function ensureDossierSet() {", "    // ---------------- e-paper playlist"),
        ("    function toggleGallery() {", "    document.body.addEventListener("),
    )
    parts: list[str] = []
    for start, end in slices:
        s_idx = ui.index(start)
        e_idx = ui.index(end, s_idx)
        parts.append(ui[s_idx:e_idx])
    return "\n".join(parts)


def _run_node_rating_scenario(tmp_path: Path, name: str, scenario_js: str) -> dict[str, Any]:
    node = shutil.which("node")
    assert node is not None, "node is required to execute companion rating UI handlers"

    runtime = _extract_rating_feedback_runtime()
    harness = r"""
const toasts = [];
const fetchedUrls = [];
let galleryMode = false;
let dossierSet = new Set();
let lastListPayload = null;
let workQueue = [];
let queueIndex = -1;
let renderedWorkId = null;
let requestedWorkId = null;
let workLoadSeq = 1;
let workLoadPending = false;
let detailOpenedAt = null;
let selectedChips = new Set();
let currentQuality = null;
let currentFit = null;
const RATING_SCHEME = "two-axis-10";

const resultsEl = { innerHTML: "" };
const toastEl = {
  classList: { add() {}, remove() {} },
  set textContent(v) { toasts.push(String(v)); },
};
const libraryToggleEl = { textContent: "" };
const notesEl = { value: "" };
const surfaceEl = { value: "companion-app" };

const document = {
  body: { classList: { add() {}, remove() {} } },
  querySelectorAll(sel) {
    if (sel === ".chip-freetext") return [];
    return [];
  },
  getElementById(id) {
    if (id === "results") return resultsEl;
    if (id === "toast") return toastEl;
    if (id === "library-toggle") return libraryToggleEl;
    if (id === "rate_notes") return notesEl;
    if (id === "surface_select") return surfaceEl;
    return null;
  },
  querySelector(sel) {
    if (!resultsEl.innerHTML) return null;
    if (sel.startsWith('tr[data-wid="')) {
      const wid = sel.slice('tr[data-wid="'.length, -2);
      const re = new RegExp(`<tr data-wid="${wid.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}"[\\s\\S]*?</tr>`);
      const m = resultsEl.innerHTML.match(re);
      if (!m) return null;
      const rowHtml = m[0];
      return {
        querySelector(inner) {
          if (inner !== ".rating-cell") return null;
          const cm = rowHtml.match(/<td class="rating-cell">([\s\S]*?)<\/td>/);
          return cm ? { _html: cm[1], set innerHTML(v) { this._html = v; } } : null;
        },
      };
    }
    if (sel.startsWith('figure.card[data-wid="')) {
      const wid = sel.slice('figure.card[data-wid="'.length, -2);
      const re = new RegExp(
        `<figure class="card" data-wid="${wid.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}"[\\s\\S]*?</figure>`
      );
      const m = resultsEl.innerHTML.match(re);
      if (!m) return null;
      const cardHtml = m[0];
      return {
        querySelector(inner) {
          if (inner === ".card-thumb") {
            const tm = cardHtml.match(/<div class="card-thumb">([\s\S]*?)<\/div>/);
            return tm
              ? {
                  _html: tm[1],
                  appendChild(node) {
                    this._html += node.outerHTML || "";
                  },
                }
              : null;
          }
          if (inner === ".card-rating") {
            const rm = cardHtml.match(/<span class="card-rating">([\s\S]*?)<\/span>/);
            return rm
              ? {
                  _html: rm[1],
                  set innerHTML(v) { this._html = v; },
                  remove() {},
                }
              : null;
          }
          return null;
        },
        _cardHtml: cardHtml,
      };
    }
    return null;
  },
  createElement(tag) {
    return { tagName: tag.toUpperCase(), className: "", outerHTML: `<${tag}></${tag}>` };
  },
};

const localStorage = { getItem: () => null, setItem() {} };
global.setTimeout = (fn) => { fn(); return 0; };
const syncDetailQueueControls = () => {};
const openWork = () => {};

function makeSyntheticQueue() {
  return {
    total: 2,
    works: [
      {
        work_id: "work-a",
        title: "Painting A",
        artist_name: "Artist A",
        year: 1650,
        n_variants: 0,
        _last_quality: null,
        _last_fit: null,
        _last_rating: null,
        _n_ratings: 0,
      },
      {
        work_id: "work-b",
        title: "Painting B",
        artist_name: "Artist B",
        year: 1660,
        n_variants: 0,
        _last_quality: null,
        _last_fit: null,
        _last_rating: null,
        _n_ratings: 0,
      },
    ],
  };
}

let rateHandler = async (_url, options) => {
  const body = JSON.parse(options.body);
  return {
    ok: true,
    status: 200,
    json: async () => ({
      ok: true,
      event: {
        work_id: "work-a",
        quality: body.quality,
        fit: body.fit,
        rating: body.rating ?? null,
      },
      total_ratings_for_work: 1,
    }),
  };
};

const fetch = async (url, options = {}) => {
  fetchedUrls.push(url);
  if (url === "/debug/log") {
    return { ok: true, json: async () => ({ ok: true }) };
  }
  const rateMatch = url.match(/^\/works\/([^/]+)\/rate$/);
  if (rateMatch && options.method === "POST") {
    return rateHandler(url, options);
  }
  if (url === "/dossiers") {
    return { ok: true, json: async () => ({ work_ids: [] }) };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};

function badgeInHtml(html, wid) {
  if (html.includes(`data-wid="${wid}"`)) {
  }
  return html.includes("Q8") && html.includes("F6");
}

function countBadge(html) {
  const m = html.match(/×(\d+)/);
  return m ? parseInt(m[1], 10) : null;
}
"""

    runner = tmp_path / f"rating-feedback-{name}.cjs"
    runner.write_text(
        harness
        + "\n"
        + runtime
        + "\n(async () => {\n"
        + scenario_js
        + "\n})().catch((err) => { console.error(err); process.exitCode = 1; });\n",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(runner)], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"Node scenario {name!r} failed:\n{proc.stderr}\n{proc.stdout}"
    return json.loads(proc.stdout)


def test_toggle_after_list_save_keeps_badge_without_refetch(tmp_path: Path) -> None:
    observed = _run_node_rating_scenario(
        tmp_path,
        "list-toggle",
        r"""
lastListPayload = makeSyntheticQueue();
galleryMode = false;
renderListPayload(lastListPayload);
renderedWorkId = "work-a";
requestedWorkId = "work-a";
currentQuality = 8;
currentFit = 6;
await submitRating("work-a", false);
const afterSaveTable = resultsEl.innerHTML;
const cachedAfterSave = JSON.parse(JSON.stringify(lastListPayload.works[0]));

toggleGallery();
toggleGallery();
const afterTwoToggles = resultsEl.innerHTML;
const worksFetches = fetchedUrls.filter((u) => u === "/works" || u.startsWith("/works?"));

console.log(JSON.stringify({
  afterSaveTable,
  afterTwoToggles,
  cachedAfterSave,
  cachedAfterToggle: lastListPayload.works[0],
  worksFetches,
}));
""",
    )
    assert observed["cachedAfterSave"]["_last_quality"] == 8
    assert observed["cachedAfterSave"]["_last_fit"] == 6
    assert observed["cachedAfterSave"]["_n_ratings"] == 1
    assert "Q8" in observed["afterTwoToggles"] and "F6" in observed["afterTwoToggles"]
    assert observed["cachedAfterToggle"]["_n_ratings"] == 1
    assert observed["worksFetches"] == []


def test_toggle_after_gallery_save_keeps_badge_without_refetch(tmp_path: Path) -> None:
    observed = _run_node_rating_scenario(
        tmp_path,
        "gallery-toggle",
        r"""
lastListPayload = makeSyntheticQueue();
galleryMode = true;
renderListPayload(lastListPayload);
renderedWorkId = "work-a";
requestedWorkId = "work-a";
currentQuality = 8;
currentFit = 6;
await submitRating("work-a", false);
const afterSaveGallery = resultsEl.innerHTML;

toggleGallery();
toggleGallery();
const afterTwoToggles = resultsEl.innerHTML;

console.log(JSON.stringify({ afterSaveGallery, afterTwoToggles, cached: lastListPayload.works[0] }));
""",
    )
    assert "Q8" in observed["afterTwoToggles"] and "F6" in observed["afterTwoToggles"]
    assert observed["cached"]["_n_ratings"] == 1


def test_one_axis_save_uses_acknowledged_event_only(tmp_path: Path) -> None:
    observed = _run_node_rating_scenario(
        tmp_path,
        "one-axis",
        r"""
lastListPayload = makeSyntheticQueue();
lastListPayload.works[0]._last_quality = 5;
lastListPayload.works[0]._last_fit = 4;
lastListPayload.works[0]._n_ratings = 2;
galleryMode = false;
renderListPayload(lastListPayload);
renderedWorkId = "work-a";
requestedWorkId = "work-a";
currentQuality = 8;
currentFit = 9; // stale UI selection — response must win

rateHandler = async (_url, options) => {
  const body = JSON.parse(options.body);
  return {
    ok: true,
    json: async () => ({
      ok: true,
      event: { work_id: "work-a", quality: body.quality, fit: null, rating: null },
      total_ratings_for_work: 3,
    }),
  };
};

await submitRating("work-a", false);
toggleGallery();
toggleGallery();

console.log(JSON.stringify({
  row: lastListPayload.works[0],
  html: resultsEl.innerHTML,
}));
""",
    )
    row = observed["row"]
    assert row["_last_quality"] == 8
    assert row["_last_fit"] is None
    assert row["_n_ratings"] == 3
    assert "Q8" in observed["html"]
    assert "F9" not in observed["html"]
    assert "F—" in observed["html"] or "F&#" not in observed["html"]


def test_rejected_save_leaves_cache_and_badge_unchanged(tmp_path: Path) -> None:
    observed = _run_node_rating_scenario(
        tmp_path,
        "rejected",
        r"""
lastListPayload = makeSyntheticQueue();
lastListPayload.works[0]._last_quality = 7;
lastListPayload.works[0]._last_fit = 5;
lastListPayload.works[0]._n_ratings = 4;
galleryMode = false;
renderListPayload(lastListPayload);
const beforeHtml = resultsEl.innerHTML;
renderedWorkId = "work-a";
requestedWorkId = "work-a";
currentQuality = 1;
currentFit = 1;

rateHandler = async () => ({ ok: false, status: 500, json: async () => ({}) });
await submitRating("work-a", false);
toggleGallery();
toggleGallery();

console.log(JSON.stringify({
  row: lastListPayload.works[0],
  html: resultsEl.innerHTML,
  beforeHtml,
}));
""",
    )
    row = observed["row"]
    assert row["_last_quality"] == 7
    assert row["_last_fit"] == 5
    assert row["_n_ratings"] == 4
    assert "Q7" in observed["html"] and "F5" in observed["html"]
    assert "×4" in observed["html"]


def test_cache_update_deliberate_break_and_restore() -> None:
    """Removing the lastListPayload cache write must fail the toggle scenario."""
    from fine_art_archive.api.main import UI_FILE

    text = UI_FILE.read_text(encoding="utf-8")
    needle = "cached._last_quality = qAck;"
    assert needle in text
    broken = text.replace(
        "      if (lastListPayload && Array.isArray(lastListPayload.works)) {\n"
        "        const cached = lastListPayload.works.find((w) => w.work_id === targetWorkId);\n"
        "        if (cached) {\n"
        "          cached._last_quality = qAck;\n"
        "          cached._last_fit = fAck;\n"
        "          cached._n_ratings = n;",
        "      if (lastListPayload && Array.isArray(lastListPayload.works)) {\n"
        "        const cached = lastListPayload.works.find((w) => w.work_id === targetWorkId);\n"
        "        if (cached) {\n"
        "          /* deliberate break: skip cache update */\n",
        1,
    )
    pytest_args = (
        sys.executable,
        "-m",
        "pytest",
        "tests/test_companion_rating_feedback.py",
        "-k",
        "toggle_after_list_save_keeps_badge",
        "--no-cov",
        "-q",
        "-o",
        "addopts=",
    )

    baseline = subprocess.run(pytest_args, capture_output=True, text=True, timeout=120)
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr

    try:
        UI_FILE.write_text(broken, encoding="utf-8")
        failure = subprocess.run(pytest_args, capture_output=True, text=True, timeout=120)
        assert failure.returncode != 0, "expected toggle test to fail without cache update"
    finally:
        UI_FILE.write_text(text, encoding="utf-8")

    restored = subprocess.run(pytest_args, capture_output=True, text=True, timeout=120)
    assert restored.returncode == 0, restored.stdout + restored.stderr
