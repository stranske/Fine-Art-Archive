# `source_image` and `crop_region` (beside `meta.schema.json`)

Machine-readable contract: `meta.schema.json` properties `source_image` and
`source_image.crop_region`. Prose here is the operational interpretation for
readers and for `scripts/cut_parent_derivative.py`.

## What `source_image` names

`source_image` points at the **pre-archive parent** of this work's master — the
file that lived in the Photos library (usually under
`Pictures/Personal Photos/Originals/`) before ingest. It is **not**:

| Field | Points at |
| --- | --- |
| `files.master.ingested_from` | Staging path the ingest pipeline read |
| `files.variants[]` / `files.variant_of` | Another **archived** work |
| `derived_from` | A **section** of another archived work (forces null work Q-ID) |

`path` is relative to the **Dropbox account root** (locator, not identity).
`content_hash` / `sha256` carry identity when known. `method` and `confidence`
record how the link was established; do not inflate them.

## What `crop_region` means

When present, `crop_region` is a string `x,y,w,h` in **parent pixel coordinates**
(top-left origin, same orientation as the parent file):

- `x`, `y` — left and top edge of the rectangle in the parent image
- `w`, `h` — width and height in pixels (integers ≥ 1)

Semantics: the archived **master** is a display crop taken from that rectangle of
the parent. The parent pixels outside the rectangle are not part of the master,
but they are still available when **re-cutting** a different device aspect.

`crop_region` does **not** mean "delete the stored crop and keep only the
parent". Stored crops are often tonally edited (HDR, frame masks); see
`docs/PROJECT_TODO.md` §2. It **does** mean "start reframing from the known
geometry on the parent" instead of re-finding the original by hand.

The same `x,y,w,h` form appears on `derived_from.region` when coordinates are
known; that field describes a section of another **archived** work, not an
external parent.

## Consumer: reframing from parent + region

`fine_art_archive.lineage.parent_derivative` and
`scripts/cut_parent_derivative.py` implement one local operation:

1. Load and **validate** the sidecar via `fine_art_archive.sidecar.load_validated`.
2. Resolve `source_image.path` under a caller-supplied Dropbox root (or an
   explicit `--parent` override).
3. Require a syntactically valid `crop_region` that lies fully inside the parent.
4. Compute the **largest** crop on the parent with the requested display aspect
   (see `DISPLAY_ASPECTS` in `fine_art_archive.display.crops`) that still **fully
   contains** the recorded region, centered on that region when possible, then
   clamped to the parent bounds.
5. Write the result only to an explicit `--output` path. Parent, master, and
   sidecar on disk are never modified.

Invalid provenance (missing `source_image`, missing `crop_region`, malformed
region, out-of-bounds region, unreadable parent) yields a **short diagnostic**
and a non-zero exit code; inputs are left unchanged.

## Coordinate example

Parent: 3200×1800 px. Sidecar records `crop_region: 400,200,1600,900` (a 16:9
window that became the master). A new 9:16 panel needs a portrait box on the
parent that still includes that 1600×900 window; the derivative command expands
around the recorded rectangle to 9:16 without reading the archived master
pixels.