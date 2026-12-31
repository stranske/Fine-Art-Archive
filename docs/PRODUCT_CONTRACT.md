# Product contract — stranske/Fine-Art-Archive
_First draft generated 2026-09-20 from the audit scorecard; the repo owns this file from now on. A PR that adds a user-facing route, command or page adds a line here. The audit's Phase 1.5 scores every line below and prints any surface not listed as UNSCORED._

## Purpose
Stage and curate a personal art archive, render selections for e-ink, and serve owner-review and companion display surfaces.

## Primary journey
Stage works and sidecars → build manifest → browse and filter selection → render e-ink cards/playlist → serve feed and review archive health.

## Core functions
| id | a user can … and sees … | entry point | probe (how to exercise it; vary these determinants) | status 2026-09-20 |
|---|---|---|---|---|
| C1 | an owner can stage works and sees every valid sidecar as a manifest row and browsable work | manifest CLI; `GET /works` | stage five pairs; compare expected valid IDs and count to manifest and `/works` response | WORKS |
| C2 | an owner can render a selected work and sees a panel-sized palette-quantized e-ink image | e-ink card CLI; `GET /works/{id}/eink_preview` | render red vs blue masters and request previews; compare hashes/palette | WORKS |
| C3 | an owner can build a playlist and sees selection and coverage change with filters | `POST /eink/playlists` | compare open-air vs nocturne filters; verify saved selection, metadata and rendering | WORKS |
| C4 | an owner can generate weekly review and sees a decision page based on current archive measurements | set `FAA_WORKSPACE`, then run `scripts/build_weekly_review.py --date DATE`; `scripts/render_weekly_review.py --date DATE` | build from a workspace containing the frontier, operations log, permissions and staging inputs; override one path explicitly; render the dated JSON and compare measured claims; `tests/test_weekly_review_thumb_paths.py` denial rows (`must not promote`, `may not write-new` to works, `never to` works, incidental promoted-master quarantine) and affirmative controls (standing promote-acquisitions, one-time grant) | WORKS |
| C5 | an owner can serve companion and feed and sees archive health, works and playable selection | companion script; `GET /healthz`; `GET /works`; `GET /feed/{id}/next` | serve synthetic archive; compare filtered previews and feed result | WORKS |
| C6 | an owner can rate works in the companion and sees per-work and aggregate ratings update | `GET /rating_taxonomy`; `POST /works/{work_id}/rate`; `GET /works/{work_id}/ratings`; `GET /ratings/recent`; `GET /ratings/summary` | post valid and legacy payloads in `tests/test_companion_app_api.py`; bound recent feed in `tests/test_api_delivery_boundaries.py` | WORKS |
| C7 | an owner can review autonomous acquisitions and record that they looked | `GET /acquisitions`; `POST /works/{work_id}/acquisition_review` | filter unreviewed vs reviewed and mark a work reviewed in `tests/test_acquisition_review.py` | WORKS |
| C8 | an owner can drain judgement gates for artists, works, and variant upgrades, and open the non-blocking data-concerns correction queue | `GET /review`; `GET /review/{gate_name}`; `GET /review/artists`; `POST /review/artists/{artist_qid}/decision`; `GET /review/works`; `POST /review/works/{work_qid}/decision`; `GET /review/candidate/{qid}/image`; `GET /variant_upgrades`; `POST /variant_upgrades/{existing_wid}/decision`; `GET /variant_upgrades/{existing_wid}/candidate_image`; `GET /queues`; `GET /queues/data-concerns` | gate summaries and decisions in `tests/test_review_gates.py`; variant candidate confinement in `tests/test_variant_candidate_path_confinement.py`; data-concerns queue persistence, clearing, and Review-to-queue agreement in `tests/test_api_queue_details.py` | WORKS |
| C9 | an owner can compare works two at a time and sees a ranked list with a warning when groups are not linked yet | `GET /preference/comparisons/next`; `POST /preference/comparisons`; `GET /preference/comparisons/summary` | forced picks and ranking in `tests/test_preference_comparisons.py` | WORKS |

## Known gaps at draft time
- C4 deliberately treats the review date as a label for current measurements, not a historical filesystem snapshot. The builder is read-only for archive inputs and writes only `docs/reports/weekly_review_DATE.json`; the renderer then writes the decision page.
