"""Node-driven tests for companion list, detail, and keyboard rating races."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest


def _extract_detail_runtime() -> str:
    """Extract the list, detail-load, rating, and keydown blocks from index.html."""
    from fine_art_archive.api.main import UI_FILE

    ui = UI_FILE.read_text(encoding="utf-8")
    slices = (
        ("    // ----- state -----", "    // ----- subject reviewer panel -----"),
        ("    // ----- queue navigation -----", "    // ----- viewport tier detection -----"),
        ("    // ----- fullscreen / focus mode -----", "    // ----- chip toggle -----"),
        (
            "    // Fetch + render the full per-work rating history into the detail view.",
            "    // ----- URL hash handling: #wid=<id> opens that work on load -----",
        ),
        ("    function exitQueue() {", "    // ---------------- e-paper playlist"),
        ("    function toggleGallery() {", "  </script>"),
    )
    parts: list[str] = []
    for start, end in slices:
        s_idx = ui.index(start)
        e_idx = ui.index(end, s_idx)
        parts.append(ui[s_idx:e_idx])
    return "\n".join(parts)


def _run_node_scenario(tmp_path: Path, name: str, scenario_js: str) -> dict[str, Any]:
    """Compile and execute the extracted UI functions against a deferred-fetch harness."""
    node = shutil.which("node")
    assert node is not None, "node is required to execute companion UI handlers"

    runtime = _extract_detail_runtime()
    harness = r"""
class MockClassList {
  constructor() { this._set = new Set(); }
  add(...names) { for (const n of names) this._set.add(n); }
  remove(...names) { for (const n of names) this._set.delete(n); }
  contains(name) { return this._set.has(name); }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) { this._set.delete(name); return false; }
      this._set.add(name); return true;
    }
    if (force) this._set.add(name); else this._set.delete(name);
    return !!force;
  }
}

const bodyClassList = new MockClassList();
const detailClassList = new MockClassList();
const toastClassList = new MockClassList();
const toasts = [];
const historyUrls = [];
const htmxCalls = [];
const ratingPosts = [];
const workRequests = [];
const pendingWorkFetches = new Map(); // wid -> [{resolve, reject, url}]
const pendingQueueFetches = new Map();
const keydownListeners = [];
const bodyEventListeners = new Map();
const bodyChildren = [];
let dzEscRegistrations = 0;
let osdDestroyCount = 0;
let osdOpenCount = 0;

const toolbarState = {
  posEl: { textContent: "" },
  prevBtn: { disabled: false },
  nextBtn: { disabled: false },
};

const detailEl = {
  classList: detailClassList,
  _html: "",
  get innerHTML() { return this._html; },
  set innerHTML(v) {
    this._html = String(v);
    syncImgFromDetailHtml();
    const posMatch = this._html.match(/<span class="pos">([^<]*)<\/span>/);
    toolbarState.posEl.textContent = posMatch ? posMatch[1] : "";
    const prevMatch = this._html.match(/<button\b[^>]*onclick="prevWork\(\)"[^>]*>/);
    toolbarState.prevBtn.disabled = !!(prevMatch && /\bdisabled\b/.test(prevMatch[0]));
    const nextMatch = this._html.match(/<button\b[^>]*onclick="nextWork\(\)"[^>]*>/);
    toolbarState.nextBtn.disabled = !!(nextMatch && /\bdisabled\b/.test(nextMatch[0]));
  },
};

const toastEl = {
  classList: toastClassList,
  _text: "",
  get textContent() { return this._text; },
  set textContent(v) {
    this._text = String(v);
    toasts.push(this._text);
  },
};

const pickerEl = {
  value: "",
  options: ["", "Alpha", "Beta"].map((value) => ({ value, textContent: value })),
};
const resultsEl = {
  id: "results",
  writes: 0,
  _html: "",
  get innerHTML() { return this._html; },
  set innerHTML(value) {
    this.writes += 1;
    this._html = value;
  },
};
const ratingHistoryEl = { textContent: "", innerHTML: "" };
const notesEl = { value: "" };
const surfaceEl = { value: "companion-app" };
const fullresToggleEl = { textContent: "Full-res" };

const imagePaneImg = {
  _src: "",
  get src() { return this._src; },
  set src(v) {
    this._src = String(v);
    if (detailEl._html.includes("<img")) {
      detailEl._html = detailEl._html.replace(/<img\s+src="[^"]*"/, `<img src="${this._src}"`);
    }
  },
};

function syncImgFromDetailHtml() {
  const m = detailEl._html.match(/<img\s+src="([^"]+)"/);
  imagePaneImg._src = m ? m[1] : "";
}

function makeOverlayEl() {
  const el = {
    id: "",
    _html: "",
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); },
    querySelector(sel) {
      if (sel === ".osd-title") {
        return {
          _text: "",
          get textContent() { return this._text; },
          set textContent(v) { this._text = v; },
        };
      }
      return null;
    },
    querySelectorAll: () => [],
    remove() {
      const idx = bodyChildren.findIndex((node) => node === el);
      if (idx >= 0) bodyChildren.splice(idx, 1);
    },
  };
  return el;
}

const osdCanvasEl = { id: "osd-canvas" };
const elementById = {
  detail: detailEl,
  results: resultsEl,
  toast: toastEl,
  "queue-picker": pickerEl,
  "rating-history": ratingHistoryEl,
  rate_notes: notesEl,
  surface_select: surfaceEl,
  "fullres-toggle": fullresToggleEl,
  "osd-canvas": osdCanvasEl,
};

const document = {
  body: {
    classList: bodyClassList,
    appendChild(el) { bodyChildren.push(el); },
    addEventListener(type, listener) { bodyEventListeners.set(type, listener); },
  },
  fullscreenElement: null,
  exitFullscreen: async () => {},
  createElement: (_tag) => makeOverlayEl(),
  addEventListener: (type, fn) => {
    if (type === "keydown") {
      keydownListeners.push(fn);
      if (fn.name === "_dzEsc") dzEscRegistrations += 1;
    }
  },
  removeEventListener: (type, fn) => {
    if (type === "keydown" && fn.name === "_dzEsc") {
      const idx = keydownListeners.indexOf(fn);
      if (idx >= 0) keydownListeners.splice(idx, 1);
    }
  },
  getElementById: (id) => {
    if (id === "osd-overlay") {
      return bodyChildren.find((el) => el.id === "osd-overlay") || null;
    }
    if (elementById[id]) return elementById[id];
    return null;
  },
  querySelector: (sel) => {
    if (sel === "#detail .detail-toolbar .pos") return toolbarState.posEl;
    if (sel === '#detail .detail-toolbar button[data-nav="prev"]') return toolbarState.prevBtn;
    if (sel === '#detail .detail-toolbar button[data-nav="next"]') return toolbarState.nextBtn;
    if (sel === "#image-pane img") return imagePaneImg;
    return null;
  },
  querySelectorAll: (sel) => {
    if (sel !== ".modality-btn") return [];
    const buttons = [];
    const re = /<button class="modality-btn([^"]*)" data-mod="([^"]*)"/g;
    let match;
    while ((match = re.exec(detailEl._html)) !== null) {
      const dataMod = match[2];
      buttons.push({
        dataset: { mod: dataMod },
        classList: {
          toggle(cls, on) {
            if (cls !== "active") return;
            const esc = dataMod.replace(/"/g, "&quot;");
            const activeRe = new RegExp(
              `<button class="modality-btn([^"]*)" data-mod="${esc.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&")}"`
            );
            detailEl._html = detailEl._html.replace(activeRe, (_full, clsPart) => {
              let next = clsPart.replace(/\s*active/g, "");
              if (on) next = next.includes("active") ? next : next + " active";
              return `<button class="modality-btn${next}" data-mod="${esc}"`;
            });
          },
        },
      });
    }
    return buttons;
  },
};

const window = { scrollTo: () => {} };
global.OpenSeadragon = () => {
  osdOpenCount += 1;
  return {
    destroy() { osdDestroyCount += 1; },
    open() {},
  };
};
const history = { replaceState: (_s, _t, url) => { historyUrls.push(url); } };
const location = { pathname: "/", hash: "" };
const storageMap = new Map();
const localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => { storageMap.set(k, String(v)); },
  removeItem: (k) => { storageMap.delete(k); },
};
const browseLoads = [];
function startBrowse(path = "/works?limit=50") {
  const xhr = { responseText: "" };
  const detail = { xhr, requestConfig: { path }, target: resultsEl };
  const requestEvent = {
    detail,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
  };
  bodyEventListeners.get("htmx:beforeRequest")?.(requestEvent);
  const load = {
    canceled: requestEvent.defaultPrevented,
    respond(payload) {
      if (this.canceled) throw new Error("Browse request was canceled");
      xhr.responseText = JSON.stringify(payload);
      const swapEvent = { detail: { ...detail, shouldSwap: true } };
      bodyEventListeners.get("htmx:beforeSwap")?.(swapEvent);
      if (swapEvent.detail.shouldSwap) resultsEl.innerHTML = xhr.responseText;
      bodyEventListeners.get("htmx:afterRequest")?.({ detail });
    },
  };
  browseLoads.push(load);
  return load;
}
const htmx = {
  ajax(method, url, target) {
    htmxCalls.push({ method, url, target });
    return startBrowse(url);
  },
};

// Non-detail helpers referenced by openWork / renderDetail / closeDetail.
const leaveCompareView = () => {};
const renderSubjectPanel = (data) => `<div class="subject-panel">${data.work_id}</div>`;
const renderDossierBrief = (_data, wid) => `<div class="dossier">${wid}</div>`;
const maybeApplyAutoLayout = () => {};
const applyCollapseDefaults = () => {};
const updateRatingHud = () => {};

// Track timers so tests run deterministically without hanging on Save & Next.
const scheduledTimers = [];
const autoOpenTimers = [];
const realSetTimeout = global.setTimeout;
global.setTimeout = (fn, ms) => {
  if (ms === 200) {
    autoOpenTimers.push(fn);
    return autoOpenTimers.length;
  }
  if (ms === 250) {
    scheduledTimers.push(fn);
    return scheduledTimers.length;
  }
  return realSetTimeout(fn, 0);
};

function listPayload(name, ...workIds) {
  return { name, total: workIds.length, works: workIds.map((work_id) => ({ work_id })) };
}

function selectQueue(name) {
  pickerEl.value = name;
  return loadQueueFromPicker();
}

function respondToQueue(name, json) {
  const resolve = pendingQueueFetches.get(name).shift();
  resolve({ ok: true, json });
}

function finishQueue(name, ...workIds) {
  respondToQueue(name, async () => listPayload(name, ...workIds));
}

function inspectList() {
  return {
    picker: pickerEl.value,
    rows: Array.from(resultsEl.innerHTML.matchAll(/data-wid="([^"]+)"/g), (m) => m[1]),
    queue: [...workQueue],
  };
}

function runAutoOpenTimers() {
  for (const timer of autoOpenTimers.splice(0)) timer();
}

function makeWorkPayload(wid, title, third) {
  const payload = {
    work_id: wid,
    title: title || ("Title for " + wid),
    artist: { name: "Artist " + wid },
    year: "1650",
    files: { master: { dimensions_px: [1200, 900], size_bytes: 500000 }, variants: [] },
  };
  if (Array.isArray(third)) {
    payload.modalities = third;
  } else if (third && typeof third === "object") {
    if (third.modalities) payload.modalities = third.modalities;
    if ("deepzoom" in third) payload.deepzoom = third.deepzoom;
  }
  return payload;
}

function dzEscListenerCount() {
  return keydownListeners.filter((fn) => fn.name === "_dzEsc").length;
}

function nextDeferredFor(wid) {
  const queue = pendingWorkFetches.get(wid) || [];
  if (!queue.length) throw new Error("no pending fetch for " + wid);
  return queue.shift();
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
  }
}

function dispatchKey(key, extra = {}) {
  const ev = {
    key,
    shiftKey: !!extra.shiftKey,
    target: { tagName: extra.tagName || "BODY" },
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() { this.propagationStopped = true; },
    defaultPrevented: false,
    propagationStopped: false,
  };
  for (const fn of keydownListeners) fn(ev);
  return ev;
}

function inspectDetailHtml() {
  const html = detailEl.innerHTML;
  const imgMatch = html.match(/<img\s+src="([^"]+)"/);
  const modActiveBtns = [];
  const modBtnRe = /<button class="modality-btn([^"]*)" data-mod="([^"]*)"/g;
  let modM;
  while ((modM = modBtnRe.exec(html)) !== null) {
    if (/\bactive\b/.test(modM[1])) modActiveBtns.push(modM[2]);
  }
  const saveMatches = Array.from(
    html.matchAll(/onclick="submitRating\('([^']+)',\s*(false|true)\)"/g),
    (m) => ({ workId: m[1], advance: m[2] === "true" })
  );
  return {
    imgSrc: imgMatch ? imgMatch[1] : null,
    activeModality: modActiveBtns.length === 1 ? modActiveBtns[0] : null,
    modalityState: currentModality,
    fullResOn,
    saveButtons: saveMatches,
    hasQueueBadge: html.includes('class="queue-badge"'),
    posText: toolbarState.posEl.textContent,
    prevDisabled: toolbarState.prevBtn.disabled,
    nextDisabled: toolbarState.nextBtn.disabled,
    detailMode: document.body.classList.contains("detail-mode"),
    detailOpen: detailEl.classList.contains("open"),
    currentWorkId,
    renderedWorkId,
    requestedWorkId,
    queueIndex,
  };
}

const fetch = (url, options = {}) => {
  if (url === "/debug/log") {
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
  }
  if (url === "/dossiers") {
    return Promise.resolve({ ok: true, json: async () => ({ work_ids: [] }) });
  }
  if (url.startsWith("/queues/")) {
    const name = decodeURIComponent(url.slice("/queues/".length));
    return new Promise((resolve) => {
      if (!pendingQueueFetches.has(name)) pendingQueueFetches.set(name, []);
      pendingQueueFetches.get(name).push(resolve);
    });
  }
  const rateMatch = url.match(/^\/works\/([^/]+)\/rate$/);
  if (rateMatch && options.method === "POST") {
    ratingPosts.push({
      url,
      workId: decodeURIComponent(rateMatch[1]),
      body: JSON.parse(options.body),
    });
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ ok: true, total_ratings_for_work: ratingPosts.length }),
    });
  }
  if (/^\/works\/[^/]+\/ratings$/.test(url)) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ ratings: [] }),
    });
  }
  const dzMatch = url.match(/^\/works\/([^/]+)\/deepzoom$/);
  if (dzMatch) {
    const wid = decodeURIComponent(dzMatch[1]);
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        layers: [{ layer: "VIS", label: "Visible", width: 12000, height: 9000 }],
        work_id: wid,
      }),
    });
  }
  const workMatch = url.match(/^\/works\/([^/?]+)$/);
  if (workMatch) {
    const wid = decodeURIComponent(workMatch[1]);
    workRequests.push(wid);
    return new Promise((resolve, reject) => {
      if (!pendingWorkFetches.has(wid)) pendingWorkFetches.set(wid, []);
      pendingWorkFetches.get(wid).push({ resolve, reject, url });
    });
  }
  return Promise.reject(new Error("unexpected fetch url: " + url));
};
"""

    runner = tmp_path / f"detail-{name}.cjs"
    runner.write_text(
        harness
        + "\n"
        + runtime
        + "\n(async () => {\n"
        + scenario_js
        + "\n})().catch((err) => { console.error(err); process.exitCode = 1; });\n",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(runner)], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, f"Node scenario {name!r} failed:\n{proc.stderr}\n{proc.stdout}"
    parsed = json.loads(proc.stdout)
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.parametrize("detail_timing", ["rendered", "pending", "between-responses", "deferred"])
@pytest.mark.parametrize("alpha_body_pending", [False, True], ids=["late-headers", "late-body"])
@pytest.mark.parametrize("browse_search", [False, True], ids=["startup-browse", "browse-search"])
def test_reversed_queue_responses_and_late_browse_keep_beta(
    tmp_path: Path, detail_timing: str, alpha_body_pending: bool, browse_search: bool
) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "queue-response-order",
        f"const detailTiming = {json.dumps(detail_timing)};\n"
        f"const alphaBodyPending = {json.dumps(alpha_body_pending)};\n"
        f"const browseSearch = {json.dumps(browse_search)};\n"
        """
if (browseSearch) {
  startBrowse().respond(listPayload("Browse", "initial-browse-first"));
}
const browse = browseSearch ? startBrowse("/works?q=landscape") : startBrowse();
const beforeQueueSelection = inspectList();
const alpha = selectQueue("Alpha");
let resolveAlphaBody;
if (alphaBodyPending) {
  respondToQueue("Alpha", () => new Promise((resolve) => { resolveAlphaBody = resolve; }));
  await flushMicrotasks();
}
const beta = selectQueue("Beta");

function inspectQueueList() {
  return { ...inspectList(), labels: pickerEl.options.map((option) => option.textContent) };
}

async function finishBetaDetail() {
  nextDeferredFor("beta-first").resolve({
    ok: true,
    json: async () => makeWorkPayload("beta-first"),
  });
  await flushMicrotasks();
}

finishQueue("Beta", "beta-first", "beta-second");
await beta;
const afterBeta = inspectQueueList();
const writesAfterBeta = resultsEl.writes;
if (detailTiming === "rendered" || detailTiming === "pending") runAutoOpenTimers();
if (detailTiming === "rendered") await finishBetaDetail();
const timersBeforeLateResponses = autoOpenTimers.length;
if (alphaBodyPending) {
  resolveAlphaBody(listPayload("Alpha", "alpha-first"));
} else {
  finishQueue("Alpha", "alpha-first");
}
await alpha;
const afterAlpha = inspectQueueList();
const writesAfterAlpha = resultsEl.writes;
const timersAfterAlpha = autoOpenTimers.length;
if (detailTiming === "between-responses") runAutoOpenTimers();
const requestsBeforeBrowse = [...workRequests];
const timersBeforeBrowse = autoOpenTimers.length;
browse.respond(listPayload("Browse", "browse-first"));
const afterBrowse = inspectQueueList();
const lateListWrites = {
  alpha: writesAfterAlpha - writesAfterBeta,
  browse: resultsEl.writes - writesAfterAlpha,
};
const lateAutoOpenTimers = {
  alpha: timersAfterAlpha - timersBeforeLateResponses,
  browse: autoOpenTimers.length - timersBeforeBrowse,
};
const searchCanceled = startBrowse("/works").canceled;
const requestsBeforeDetailFinishes = [...workRequests];
const renderedBeforeDetailFinishes = inspectDetailHtml().renderedWorkId;

runAutoOpenTimers();
if (detailTiming !== "rendered") await finishBetaDetail();
const automaticOpens = [...workRequests];
const detail = inspectDetailHtml();

toggleGallery();
await flushMicrotasks();
const galleryList = inspectQueueList();
const showsGallery = resultsEl.innerHTML.includes('<div class="gallery">');
toggleGallery();
const restoredList = inspectQueueList();
const showsTable = resultsEl.innerHTML.includes("<table>");

nextWork();
const nextDetail = pendingWorkFetches.get("beta-second")?.shift();
if (nextDetail) {
  nextDetail.resolve({ ok: true, json: async () => makeWorkPayload("beta-second") });
  await flushMicrotasks();
}
console.log(JSON.stringify({
  beforeQueueSelection, afterBeta, afterAlpha, afterBrowse,
  lateListWrites, lateAutoOpenTimers, searchCanceled,
  requestsBeforeBrowse, requestsBeforeDetailFinishes, renderedBeforeDetailFinishes,
  automaticOpens, detail, galleryList, showsGallery, restoredList, showsTable,
  workRequests, afterNext: inspectDetailHtml(),
}));
""",
    )

    initial_rows = ["initial-browse-first"] if browse_search else []
    assert observed["beforeQueueSelection"] == {
        "picker": "",
        "rows": initial_rows,
        "queue": initial_rows,
    }
    expected = {
        "picker": "Beta",
        "labels": ["", "Alpha", "Beta (2)"],
        "rows": ["beta-first", "beta-second"],
        "queue": ["beta-first", "beta-second"],
    }
    assert observed["afterBeta"] == expected
    assert observed["afterAlpha"] == expected
    assert observed["afterBrowse"] == expected
    assert observed["lateListWrites"] == {"alpha": 0, "browse": 0}
    assert observed["lateAutoOpenTimers"] == {"alpha": 0, "browse": 0}
    assert observed["searchCanceled"] is True
    expected_requests = [] if detail_timing == "deferred" else ["beta-first"]
    assert observed["requestsBeforeBrowse"] == expected_requests
    assert observed["requestsBeforeDetailFinishes"] == expected_requests
    assert observed["renderedBeforeDetailFinishes"] == (
        "beta-first" if detail_timing == "rendered" else None
    )
    assert observed["automaticOpens"] == ["beta-first"]
    assert observed["detail"]["detailOpen"] is True
    assert observed["detail"]["renderedWorkId"] == "beta-first"
    assert observed["detail"]["imgSrc"] == "/works/beta-first/image?max=1600"
    assert observed["detail"]["posText"] == "1 of 2"
    assert observed["detail"]["nextDisabled"] is False
    assert observed["showsGallery"] is True
    assert observed["galleryList"] == expected
    assert observed["showsTable"] is True
    assert observed["restoredList"] == expected
    assert observed["workRequests"] == ["beta-first", "beta-second"]
    assert observed["afterNext"]["renderedWorkId"] == "beta-second"
    assert observed["afterNext"]["posText"] == "2 of 2"


def test_new_queue_and_manual_open_invalidate_deferred_queue_opens(tmp_path: Path) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "queue-timer-order",
        """
const alpha = selectQueue("Alpha");
finishQueue("Alpha", "alpha-first");
await alpha;
const beta = selectQueue("Beta");
runAutoOpenTimers();
const opensWhileBetaLoads = [...workRequests];
finishQueue("Beta", "beta-first", "beta-second");
await beta;

const manual = openWork(inspectList().rows[1]);
nextDeferredFor("beta-second").resolve({
  ok: true,
  json: async () => makeWorkPayload("beta-second"),
});
await manual;
runAutoOpenTimers();
console.log(JSON.stringify({ opensWhileBetaLoads, workRequests, detail: inspectDetailHtml() }));
""",
    )

    assert observed["opensWhileBetaLoads"] == []
    assert observed["workRequests"] == ["beta-second"]
    assert observed["detail"]["renderedWorkId"] == "beta-second"


def test_latest_request_wins_when_reloading_same_queue(tmp_path: Path) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "same-queue-request-order",
        """
const older = selectQueue("Alpha");
let resolveOlderBody;
const olderBody = new Promise((resolve) => { resolveOlderBody = resolve; });
pendingQueueFetches.get("Alpha").shift()({ ok: true, json: () => olderBody });
await flushMicrotasks();

const newer = selectQueue("Alpha");
finishQueue("Alpha", "newest-first");
await newer;
resolveOlderBody(listPayload("Alpha", "old-first"));
await older;
runAutoOpenTimers();
console.log(JSON.stringify({ list: inspectList(), workRequests }));
""",
    )

    assert observed["list"] == {
        "picker": "Alpha",
        "rows": ["newest-first"],
        "queue": ["newest-first"],
    }
    assert observed["workRequests"] == ["newest-first"]


def test_exit_queue_discards_pending_list_and_auto_open_then_rates_browse_work(
    tmp_path: Path,
) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "exit-pending-queues",
        r"""
const alpha = selectQueue("Alpha");
finishQueue("Alpha", "alpha-first");
await alpha;
exitQueue();
browseLoads.at(-1).respond(listPayload("Browse", "browse-first"));
runAutoOpenTimers();
const afterExitWithTimer = inspectList();

const olderBrowse = startBrowse("/works?q=earlier");
const beta = selectQueue("Beta");
exitQueue();
browseLoads.at(-1).respond(listPayload("Browse", "browse-first", "browse-second"));
const automaticOpens = [...workRequests];

const rowClicks = [...resultsEl.innerHTML.matchAll(/onclick="openWork\('([^']+)'\)"/g)];
const rowClick = rowClicks[1];
if (!rowClick) throw new Error("Second Browse row has no detail action");
const manual = openWork(rowClick[1]);
nextDeferredFor(rowClick[1]).resolve({
  ok: true,
  json: async () => makeWorkPayload(rowClick[1]),
});
await manual;

olderBrowse.respond(listPayload("Browse search", "old-browse-first"));
const afterLateBrowse = inspectList();
finishQueue("Beta", "beta-first");
await beta;
runAutoOpenTimers();
const afterLateBeta = inspectList();

dispatchKey("q");
dispatchKey("8");
dispatchKey("Enter", { shiftKey: true });
await flushMicrotasks();
console.log(JSON.stringify({
  afterExitWithTimer, afterLateBrowse, afterLateBeta, automaticOpens, workRequests,
  detail: inspectDetailHtml(), ratingPosts,
}));
""",
    )

    assert observed["afterExitWithTimer"] == {
        "picker": "",
        "rows": ["browse-first"],
        "queue": ["browse-first"],
    }
    expected_browse = {
        "picker": "",
        "rows": ["browse-first", "browse-second"],
        "queue": ["browse-first", "browse-second"],
    }
    assert observed["afterLateBrowse"] == expected_browse
    assert observed["afterLateBeta"] == expected_browse
    assert observed["automaticOpens"] == []
    assert observed["workRequests"] == ["browse-second"]
    assert observed["detail"]["detailOpen"] is True
    assert observed["detail"]["renderedWorkId"] == "browse-second"
    assert observed["detail"]["imgSrc"] == "/works/browse-second/image?max=1600"
    assert observed["detail"]["posText"] == "2 of 2"
    assert observed["detail"]["hasQueueBadge"] is False
    assert len(observed["ratingPosts"]) == 1
    assert observed["ratingPosts"][0]["url"] == "/works/browse-second/rate"
    assert observed["ratingPosts"][0]["body"]["quality"] == 8


def test_reversed_ab_order_keeps_latest_work_b_for_view_buttons_and_keyboard_post(
    tmp_path: Path,
) -> None:
    """When A then B are opened and B resolves before A, A must be discarded."""
    observed = _run_node_scenario(
        tmp_path,
        "reversed-ab",
        """
workQueue = ["work-a", "work-b"];
const loadA = openWork("work-a");
const loadB = openWork("work-b");

// B resolves first.
nextDeferredFor("work-b").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "Painting B"),
});
await loadB;
const afterB = inspectDetailHtml();

// Stale A resolves last and must be ignored.
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;
const afterLateA = inspectDetailHtml();

// Keyboard rating + Enter must post to B.
dispatchKey("q");
dispatchKey("8");
dispatchKey("f");
dispatchKey("7");
dispatchKey("Enter");
await flushMicrotasks();

// A stale button call targeting A must also be ignored.
await submitRating("work-a", false);
await flushMicrotasks();

console.log(JSON.stringify({ afterB, afterLateA, ratingPosts, historyUrls }));
""",
    )

    after_late_a = observed["afterLateA"]
    assert after_late_a["imgSrc"] == "/works/work-b/image?max=1600"
    assert after_late_a["saveButtons"] == [
        {"workId": "work-b", "advance": False},
        {"workId": "work-b", "advance": True},
    ]
    assert after_late_a["queueIndex"] == 1
    assert after_late_a["currentWorkId"] == "work-b"
    assert after_late_a["renderedWorkId"] == "work-b"
    assert after_late_a["posText"] == "2 of 2"
    assert after_late_a["prevDisabled"] is False
    assert after_late_a["nextDisabled"] is True

    assert len(observed["ratingPosts"]) == 1
    post = observed["ratingPosts"][0]
    assert post["url"] == "/works/work-b/rate"
    assert post["workId"] == "work-b"
    assert post["body"]["quality"] == 8
    assert post["body"]["fit"] == 7


def test_pending_b_ignores_save_and_enter_until_b_is_ready(tmp_path: Path) -> None:
    """While B is still pending over visible A, neither Save nor Enter posts a rating."""
    observed = _run_node_scenario(
        tmp_path,
        "pending-b",
        """
workQueue = ["work-a", "work-b"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;

// Pick values on A, then start loading B without resolving it yet.
dispatchKey("q");
dispatchKey("6");
dispatchKey("f");
dispatchKey("5");

const loadB = openWork("work-b");
const whilePending = inspectDetailHtml();

// Both keyboard Enter / Shift+Enter and button Save calls must be ignored.
dispatchKey("Enter");
dispatchKey("Enter", { shiftKey: true });
await submitRating("work-a", false);
await submitRating("work-a", true);
await submitRating("work-b", false);
await flushMicrotasks();
const postsWhilePending = ratingPosts.slice();

// Once B finishes loading, rating B works normally.
nextDeferredFor("work-b").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "Painting B"),
});
await loadB;
const afterB = inspectDetailHtml();

dispatchKey("q");
dispatchKey("9");
dispatchKey("f");
dispatchKey("8");
dispatchKey("Enter", { shiftKey: true });
await flushMicrotasks();

console.log(JSON.stringify({
  whilePending,
  postsWhilePending,
  afterB,
  ratingPosts,
}));
""",
    )

    assert observed["whilePending"]["imgSrc"] == "/works/work-a/image?max=1600"
    assert observed["whilePending"]["queueIndex"] == 0
    assert observed["whilePending"]["posText"] == "1 of 2"
    assert observed["postsWhilePending"] == []

    assert observed["afterB"]["imgSrc"] == "/works/work-b/image?max=1600"
    assert observed["afterB"]["queueIndex"] == 1
    assert observed["afterB"]["posText"] == "2 of 2"
    assert len(observed["ratingPosts"]) == 1
    assert observed["ratingPosts"][0]["url"] == "/works/work-b/rate"
    assert observed["ratingPosts"][0]["body"]["quality"] == 9
    assert observed["ratingPosts"][0]["body"]["fit"] == 8


@pytest.mark.parametrize(
    ("failure_mode", "expected_toast"),
    [
        ("http_500", "load failed: 500"),
        ("network_error", "load error: network down"),
    ],
)
def test_failed_b_preserves_rendered_a_controls_and_blocks_rating_post(
    tmp_path: Path,
    failure_mode: str,
    expected_toast: str,
) -> None:
    """When B fails while A is visible, no rating posts for B and A's toolbar stays consistent."""
    fail_js = (
        'nextDeferredFor("work-b").resolve({ ok: false, status: 500, json: async () => ({}) });'
        if failure_mode == "http_500"
        else 'nextDeferredFor("work-b").reject(new Error("network down"));'
    )
    observed = _run_node_scenario(
        tmp_path,
        f"failed-b-{failure_mode}",
        f"""
workQueue = ["work-a", "work-b", "work-c"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({{
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
}});
await loadA;

dispatchKey("q");
dispatchKey("7");
dispatchKey("f");
dispatchKey("6");

const loadB = openWork("work-b");
{fail_js}
await loadB;
const afterFail = inspectDetailHtml();

// Neither Enter nor Save may post for B (or stale state) after B fails.
dispatchKey("Enter");
dispatchKey("Enter", {{ shiftKey: true }});
await submitRating("work-a", false);
await submitRating("work-b", false);
await flushMicrotasks();

// Next must still target work-b (index 0 -> 1), not skip ahead to work-c.
nextWork();
const requestedAfterNext = workRequests.slice();

console.log(JSON.stringify({{
  afterFail,
  ratingPosts,
  toasts,
  requestedAfterNext,
}}));
""",
    )

    after_fail = observed["afterFail"]
    assert after_fail["imgSrc"] == "/works/work-a/image?max=1600"
    assert after_fail["saveButtons"] == [
        {"workId": "work-a", "advance": False},
        {"workId": "work-a", "advance": True},
    ]
    assert after_fail["queueIndex"] == 0
    assert after_fail["currentWorkId"] == "work-a"
    assert after_fail["renderedWorkId"] == "work-a"
    assert after_fail["posText"] == "1 of 3"
    assert after_fail["prevDisabled"] is True
    assert after_fail["nextDisabled"] is False

    assert observed["ratingPosts"] == []
    assert expected_toast in observed["toasts"]
    assert observed["requestedAfterNext"] == ["work-a", "work-b", "work-b"]


def test_late_response_after_back_does_not_reopen_dismissed_work(tmp_path: Path) -> None:
    """Closing detail via Back or Esc invalidates pending loads so late responses stay closed."""
    observed = _run_node_scenario(
        tmp_path,
        "after-back",
        """
workQueue = ["work-a", "work-b"];

// Case 1: A is open, user navigates to B, then hits Back (closeDetail) before B resolves.
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;

const loadB = openWork("work-b");
closeDetail();
const rightAfterBack = inspectDetailHtml();

nextDeferredFor("work-b").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "Painting B"),
});
await loadB;
const afterLateB = inspectDetailHtml();

// Case 2: Start loading A from list view, then Back before it resolves.
const loadA2 = openWork("work-a");
closeDetail();
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA2;
const afterLateAFromList = inspectDetailHtml();

dispatchKey("Enter");
await flushMicrotasks();

console.log(JSON.stringify({
  rightAfterBack,
  afterLateB,
  afterLateAFromList,
  ratingPosts,
}));
""",
    )

    for snap in (
        observed["rightAfterBack"],
        observed["afterLateB"],
        observed["afterLateAFromList"],
    ):
        assert snap["detailMode"] is False
        assert snap["detailOpen"] is False
        assert snap["currentWorkId"] is None
        assert snap["renderedWorkId"] is None
        assert snap["queueIndex"] == -1
    assert observed["ratingPosts"] == []


def test_exit_queue_reloads_current_work_under_load_guard(tmp_path: Path) -> None:
    """exitQueue re-calls openWork and remains consistent under the load-generation guard."""
    observed = _run_node_scenario(
        tmp_path,
        "exit-queue",
        """
workQueue = ["work-a", "work-b"];
currentQueueName = "sample_queue";
pickerEl.value = "sample_queue";

const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;
const beforeExit = inspectDetailHtml();

// Start a navigation to B, then exitQueue while B is still pending.
const staleB = openWork("work-b");
exitQueue();

// Enter while exitQueue's reload is pending must not post.
dispatchKey("q");
dispatchKey("8");
dispatchKey("Enter", { shiftKey: true });
await flushMicrotasks();
const postsWhileReloading = ratingPosts.slice();

// Resolve exitQueue's reload of work-b, then resolve the older staleB late.
const firstB = nextDeferredFor("work-b");
const reloadedB = nextDeferredFor("work-b");
reloadedB.resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "Painting B"),
});
await flushMicrotasks();
const afterReload = inspectDetailHtml();

firstB.resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "Stale B"),
});
await staleB;

dispatchKey("q");
dispatchKey("9");
dispatchKey("Enter", { shiftKey: true });
await flushMicrotasks();

console.log(JSON.stringify({
  beforeExit,
  postsWhileReloading,
  afterReload,
  ratingPosts,
  htmxCalls,
  currentQueueName,
}));
""",
    )

    assert observed["beforeExit"]["hasQueueBadge"] is True
    assert observed["postsWhileReloading"] == []
    assert observed["afterReload"]["hasQueueBadge"] is False
    assert observed["afterReload"]["imgSrc"] == "/works/work-b/image?max=1600"
    assert observed["currentQueueName"] is None
    assert observed["htmxCalls"] == [
        {"method": "GET", "url": "/works?limit=50", "target": "#results"}
    ]
    assert len(observed["ratingPosts"]) == 1
    assert observed["ratingPosts"][0]["url"] == "/works/work-b/rate"
    assert observed["ratingPosts"][0]["body"]["quality"] == 9


def test_irr_on_a_then_b_without_layers_uses_visible_only_for_res_toggles(
    tmp_path: Path,
) -> None:
    """After IRR on A, opening B must not request B's absent IRR layer on resolution toggles."""
    observed = _run_node_scenario(
        tmp_path,
        "modality-a-to-b",
        """
workQueue = ["work-a", "work-b"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "A", [{ modality: "IRR", label: "IRR" }]),
});
await loadA;
setModality("work-a", "IRR");
const onA = inspectDetailHtml();

const loadB = openWork("work-b");
nextDeferredFor("work-b").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "B"),
});
await loadB;
const onB = inspectDetailHtml();

toggleFullRes();
const onBFull = inspectDetailHtml();
toggleFullRes();
const onBThumb = inspectDetailHtml();

console.log(JSON.stringify({ onA, onB, onBFull, onBThumb }));
""",
    )

    assert observed["onA"]["imgSrc"] == "/works/work-a/modality/IRR/image?max=1600"
    assert observed["onA"]["modalityState"] == "IRR"
    assert observed["onB"]["imgSrc"] == "/works/work-b/image?max=1600"
    assert observed["onB"]["modalityState"] is None
    assert observed["onBFull"]["imgSrc"] == "/works/work-b/image?max=8192"
    assert observed["onBThumb"]["imgSrc"] == "/works/work-b/image?max=1600"


def test_irr_selection_survives_fullres_toggle_on_same_work(tmp_path: Path) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "modality-fullres-same-work",
        """
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "A", [{ modality: "IRR", label: "IRR" }]),
});
await loadA;
setModality("work-a", "IRR");
toggleFullRes();
console.log(JSON.stringify(inspectDetailHtml()));
""",
    )
    snap = observed
    assert snap["imgSrc"] == "/works/work-a/modality/IRR/image?max=8192"
    assert snap["modalityState"] == "IRR"
    assert snap["fullResOn"] is True


def test_next_layered_work_starts_on_visible_not_prior_modality(tmp_path: Path) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "modality-layered-c",
        """
workQueue = ["work-a", "work-c"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "A", [{ modality: "IRR", label: "IRR" }]),
});
await loadA;
setModality("work-a", "IRR");

const loadC = openWork("work-c");
nextDeferredFor("work-c").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-c", "C", [{ modality: "XR", label: "XR" }]),
});
await loadC;
console.log(JSON.stringify(inspectDetailHtml()));
""",
    )
    snap = observed
    assert snap["imgSrc"] == "/works/work-c/image?max=1600"
    assert snap["modalityState"] is None
    assert snap["activeModality"] == ""


def test_exit_queue_rerender_keeps_modality_bar_and_image_aligned(tmp_path: Path) -> None:
    observed = _run_node_scenario(
        tmp_path,
        "exit-queue-modality",
        """
workQueue = ["work-a"];
currentQueueName = "sample_queue";
pickerEl.value = "sample_queue";

const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "A", [{ modality: "IRR", label: "IRR" }]),
});
await loadA;
setModality("work-a", "IRR");
const beforeExit = inspectDetailHtml();

exitQueue();
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "A", [{ modality: "IRR", label: "IRR" }]),
});
await flushMicrotasks();
const afterExit = inspectDetailHtml();

console.log(JSON.stringify({ beforeExit, afterExit }));
""",
    )
    assert observed["beforeExit"]["imgSrc"] == "/works/work-a/modality/IRR/image?max=1600"
    assert observed["afterExit"]["imgSrc"] == "/works/work-a/modality/IRR/image?max=1600"
    assert observed["afterExit"]["modalityState"] == "IRR"
    assert observed["afterExit"]["activeModality"] == "IRR"


def test_deepzoom_escape_keeps_detail_queue_and_draft(tmp_path: Path) -> None:
    """One Escape closes only the gigapixel overlay; the second Escape closes detail."""
    observed = _run_node_scenario(
        tmp_path,
        "dz-escape",
        """
workQueue = ["work-a", "work-b"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;

const loadB = openWork("work-b");
nextDeferredFor("work-b").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-b", "Painting B", {
    deepzoom: { layers: [{ layer: "VIS", width: 12000, height: 9000 }] },
  }),
});
await loadB;

dispatchKey("q");
dispatchKey("8");
dispatchKey("f");
dispatchKey("6");

await openDeepZoom("work-b", "Painting B");
const withOverlay = {
  overlay: !!document.getElementById("osd-overlay"),
  dzEscListeners: dzEscListenerCount(),
  ...inspectDetailHtml(),
  currentQuality,
  currentFit,
};

dispatchKey("Escape");
const afterFirstEsc = {
  overlay: !!document.getElementById("osd-overlay"),
  dzEscListeners: dzEscListenerCount(),
  osdDestroyCount,
  ...inspectDetailHtml(),
  currentQuality,
  currentFit,
  ratingPosts: ratingPosts.slice(),
};

dispatchKey("Escape");
const afterSecondEsc = inspectDetailHtml();

console.log(JSON.stringify({ withOverlay, afterFirstEsc, afterSecondEsc, osdDestroyCount }));
""",
    )

    with_overlay = observed["withOverlay"]
    assert with_overlay["overlay"] is True
    assert with_overlay["dzEscListeners"] == 1
    assert with_overlay["queueIndex"] == 1
    assert with_overlay["currentWorkId"] == "work-b"
    assert with_overlay["currentQuality"] == 8
    assert with_overlay["currentFit"] == 6

    first = observed["afterFirstEsc"]
    assert first["overlay"] is False
    assert first["dzEscListeners"] == 0
    assert first["osdDestroyCount"] == 1
    assert first["detailMode"] is True
    assert first["detailOpen"] is True
    assert first["queueIndex"] == 1
    assert first["currentWorkId"] == "work-b"
    assert first["currentQuality"] == 8
    assert first["currentFit"] == 6
    assert first["ratingPosts"] == []

    second = observed["afterSecondEsc"]
    assert second["detailMode"] is False
    assert second["currentWorkId"] is None
    assert second["queueIndex"] == -1


def test_deepzoom_reopen_does_not_accumulate_escape_callbacks(tmp_path: Path) -> None:
    """Repeated Deep Zoom open/close leaves a single _dzEsc listener while open."""
    observed = _run_node_scenario(
        tmp_path,
        "dz-reopen",
        """
workQueue = ["work-a"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;

for (let i = 0; i < 3; i++) {
  await openDeepZoom("work-a", "Painting A");
  if (dzEscListenerCount() !== 1) {
    throw new Error("expected one _dzEsc listener while open, got " + dzEscListenerCount());
  }
  closeDeepZoom();
  if (dzEscListenerCount() !== 0) {
    throw new Error("expected zero _dzEsc listeners after close, got " + dzEscListenerCount());
  }
}

console.log(JSON.stringify({
  dzEscRegistrations,
  osdDestroyCount,
  osdOpenCount,
}));
""",
    )

    assert observed["dzEscRegistrations"] == 3
    assert observed["osdDestroyCount"] == 3
    assert observed["osdOpenCount"] == 3


def test_detail_shortcuts_ignored_while_deepzoom_overlay_open(tmp_path: Path) -> None:
    """Queue and rating keys must not fire under the gigapixel overlay."""
    observed = _run_node_scenario(
        tmp_path,
        "dz-blocks-shortcuts",
        """
workQueue = ["work-a", "work-b"];
const loadA = openWork("work-a");
nextDeferredFor("work-a").resolve({
  ok: true,
  status: 200,
  json: async () => makeWorkPayload("work-a", "Painting A"),
});
await loadA;

dispatchKey("q");
dispatchKey("7");
dispatchKey("f");
dispatchKey("5");

await openDeepZoom("work-a", "Painting A");
dispatchKey("ArrowRight");
dispatchKey("q");
dispatchKey("9");
const enterEvent = dispatchKey("Enter", {tagName: "BUTTON"});
await flushMicrotasks();

console.log(JSON.stringify({
  ratingPosts,
  workRequests,
  queueIndex,
  currentWorkId,
  currentQuality,
  currentFit,
  overlayOpen: !!document.getElementById("osd-overlay"),
  enterDefaultPrevented: enterEvent.defaultPrevented,
}));
""",
    )

    assert observed["overlayOpen"] is True
    assert observed["enterDefaultPrevented"] is True
    assert observed["ratingPosts"] == []
    assert observed["workRequests"] == ["work-a"]
    assert observed["queueIndex"] == 0
    assert observed["currentWorkId"] == "work-a"
    assert observed["currentQuality"] == 7
    assert observed["currentFit"] == 5
