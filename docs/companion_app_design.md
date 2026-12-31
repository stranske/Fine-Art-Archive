# Companion App — Phase D UI and flows

Design reference for Phase D in `docs/NEXT_PHASE_PLAN.md`. The shipped surface is the
FastAPI app under `scripts/run_companion_app.sh` (default `http://127.0.0.1:8401/`), with
static UI in `src/fine_art_archive/ui/index.html`. Product contract journey **C6** in
`docs/PRODUCT_CONTRACT.md` covers the rating API probes.

## Goals

- Let the owner rate works quickly without leaving the image.
- Walk curated sets (queues) with keyboard-driven **Save & Next**.
- Escalate visual detail when the file or holding institution supports it.
- Keep long-form dossier reading off the rating screen so rating stays the primary loop.

## Focus mode

Focus mode is an immersive work-detail layout that hides list chrome and maximizes the image pane.

**Entry / exit**

- **Shift+F** toggles focus (documented in the work-detail help strip).
- Prefer the browser **Fullscreen API** on `document.documentElement` so OS chrome retreats.
- If the API call **rejects** (permission denied), fall back to CSS-only `body.fullscreen` with the
  same immersive layout; a toast names the API error.
- If `requestFullscreen` is **unsupported** (missing), Shift+F does not enter focus mode and no CSS
  fallback runs.
- **Esc** exits browser fullscreen; queue navigation and rating remain available in focus.

**Layout behavior in focus**

- Page header and queue picker hide; an on-image **queue badge** (named queue + exit) remains when
  a named queue is active.
- **Viewport tiers** (`tier-small`, `tier-medium`, `tier-large`) set panel widths/heights from
  `detectTier()` so laptops through 4K keep the rating panel readable.
- **Layout cycle (L key):** `right` (rating column beside image), `bottom` (rating strip under
  image), `overlay` (rating panel floats over the image), `image-only` (minimal HUD showing `Q·F`).
  The **L** shortcut applies only while `document.fullscreenElement` is set; the toolbar **Layout**
  button works in CSS fallback focus mode too.
- On **browser fullscreen** entry (`fullscreenchange` with an active element): auto-load **full-res**
  preview (`max=8192`) instead of the default 1600px thumbnail. **R** toggles full-res vs standard
  only while `document.fullscreenElement` is set (not in normal detail view or CSS-only fallback).
- Collapsible rating sections default **open** or **closed** by tier and layout so chip groups fit
  without scrolling on small viewports.

**Out of scope in focus**

- Dossier pages open in a separate route (`/works/{id}/dossier`) so reading does not compete with
  the rating loop.

## Two-axis rating

Ratings use scheme **`two-axis-10`**: independent **quality** (how good a piece of art is —
somewhat objective) and **fit** (how much you want to see it in rotation right now), each on a
1–10 scale in the keyboard shortcuts
(`q1`–`q9`/`q0`, `f1`–`f9`/`f0`; `0` = max). The UI also exposes tap targets for axis values.

**Submit model**

- Axis picks are held client-side until an explicit **Save** or **Save & Next** (Enter).
- POST `/works/{work_id}/rate` with `quality`, `fit`, `scheme`, `surface`, optional `notes`,
  `dwell_seconds`, `selected_reasons` (`group:chip` ids), and `freetext_by_group`.
- At least one of `quality` or `fit` must be set (legacy single-axis `rating` still accepted).
- Chip taxonomy is server-driven: GET `/rating_taxonomy` returns `RATING_TAXONOMY` groups
  (image quality, affect/mood, familiarity, direction, data concern, …). Adding chips in
  `src/fine_art_archive/api/main.py` updates the UI on refresh without HTML edits.

**Feedback**

- List rows show a **Q·F** badge after save; the badge and rating count stay on the cached
  queue row across list ↔ gallery toggles (and gallery saves) until the queue is fetched again.
  Per-work history via GET `/works/{id}/ratings`; aggregate feeds via GET `/ratings/recent` and
  GET `/ratings/summary`.
- **Rendered-work binding:** only the latest requested work can render or be rated. Stale or
  out-of-order `GET /works/{id}` responses — and any response arriving after **Back**
  (`closeDetail`) — are discarded so they cannot overwrite the active work or reopen a dismissed
  detail view. Both **Save** buttons and keyboard **Enter** / **Shift+Enter** submit only for the
  currently rendered work and are ignored while a newer requested work is still loading or has
  failed to load.

**Downstream**

- Preference modeling (Phase C) consumes the numeric rating axes and sidecars; `data:*` concern
  chips route to the computed **`data-concerns`** fix queue (`GET /queues/data-concerns`, also
  linked as a non-blocking entry on Review via `GET /review`), never into the preference vector.
- **Clearing rule:** for each work, rating events are replayed in chronological `ts` order. Any
  later event carrying a `selected_reasons` list (including `[]`) replaces the work's open `data:*`
  concerns — deselecting one chip leaves the others open, and saving with no `data:*` chips clears
  the work from the queue. Legacy events that carry no chip information (`selected_reasons` absent
  or `null`) do not clear previously flagged `data:*` concerns.
- **Unreadable log:** if `ratings_log.jsonl` cannot be read or contains corrupt lines, the
  projection reports the queue as **unavailable** (`available: false`, `count: null` on Review and
  `503` from `GET /queues/data-concerns`) rather than pretending zero concerns are open.

## Queues

Queues are ordered `work_id` lists the detail view walks with **← / →** and **Save & Next**.

**Named queues**

- JSON files under `data/queues/<name>.json`:
  `{"name": str, "description": str, "work_ids": [...]}`.
- GET `/queues` lists queues; GET `/queues/{name}` returns one (422 with detail on invalid JSON).
- Header **queue picker** loads a named queue; choice persists in `localStorage` (`faa_active_queue`).
- **Implicit queue:** when no named queue is loaded, Prev/Next uses the current filtered list from
  GET `/works` (refreshed on search/filter).

**Navigation contract**

- `workQueue` + `queueIndex` track the currently rendered work's position; advancing at end shows
  “end of queue”. If a requested work fails to load, `queueIndex`, the toolbar position label, and
  **Prev** / **Next** stay aligned with the work still rendered.
- Invalid queue files increment a health signal (`invalid_queue_*`); partial list still serves valid
  entries where the API allows.

## Depth ladder

“Depth” is how far the viewer can drill into pixels and research—not a single zoom level.

**Resolution rungs (companion image pane)**

1. **Standard preview** — GET `/works/{id}/image?max=1600` (default in non-focus).
2. **Full resolution** — same route with `max=8192` when browser fullscreen loads it on entry or
   when **R** is pressed while `document.fullscreenElement` is set.
3. **Modality stack** — when sidecars expose conservation modalities, buttons fetch
   `/works/{id}/modality/{IRR|XR|RS|UV}/image` (visible master when none selected).
   Layer selection resets to **Visible** whenever the displayed work changes (next/prev, queue
   pick, or hash navigation); resolution toggles and fullscreen entry keep the active layer for
   the work currently on screen.

**Gigapixel rung (DeepZoom)**

- When `/works/{id}/deepzoom` returns layers, **Deep zoom** opens an OpenSeadragon overlay;
  tiles are proxied/cached at `/works/{id}/dz/{layer}/{level}/{tile}` for institution-hosted
  pyramids (e.g. KHM/Getty). Esc closes the overlay without leaving the work.
- While the Deep Zoom overlay is open (outside browser fullscreen), **Escape** dismisses only the
  overlay; a second Escape returns to the list. **← / →**, rating keys (`q`/`f` + digits), and
  **Enter** do not navigate or rate the covered work until the overlay is closed.

**Research depth (dossier)**

- `/works/{id}/dossier` is a separate reading UI with a **research depth** score (0–100) from
  `_depth_report()`: section coverage (reading, stories, composition, context, provenance),
  citation breadth, and promising unread sources. POST `/works/{id}/research_request` records
  owner hints (TTL 30 days). This ladder informs whether to commission more research; it does not
  block rating.

## Related APIs (quick index)

| Concern | Routes |
|--------|--------|
| Browse | `GET /works`, `GET /works/{id}` |
| Rate | `GET /rating_taxonomy`, `POST /works/{id}/rate`, `GET /works/{id}/ratings` |
| Queues | `GET /queues`, `GET /queues/{name}` |
| Depth / reading | `GET /works/{id}/dossier`, `GET /works/{id}/deepzoom`, research request POST |
| Health | `GET /healthz` |

## Phase D completion notes

- E-ink render pipeline (dither/gamut/Spectra6) and physical device delivery remain parallel
  tracks; companion rating and queues are prerequisites for the preference model, not for SD-card
  playlist export.