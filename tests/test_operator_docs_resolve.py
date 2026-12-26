"""Guards that operator-facing plan docs cite markdown files that exist in-tree."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NEXT_PHASE_PLAN = ROOT / "docs" / "NEXT_PHASE_PLAN.md"

# Backtick-wrapped markdown paths (e.g. `docs/foo.md` or `companion_app_design.md`).
_BACKTICK_MD = re.compile(r"`([^`]+\.md)`")


def _markdown_citations(markdown: str) -> list[str]:
    return _BACKTICK_MD.findall(markdown)


def _resolve_cited_markdown(ref: str) -> Path:
    """Return the repo-root path expected for a backtick markdown citation."""
    if Path(ref).is_absolute():
        return Path(ref)
    direct = ROOT / ref
    if direct.is_file():
        return direct
    if "/" not in ref:
        under_docs = ROOT / "docs" / ref
        if under_docs.is_file():
            return under_docs
    return direct


def test_next_phase_plan_doc_references_exist() -> None:
    """Every backtick ``*.md`` path in NEXT_PHASE_PLAN.md exists under the repo root."""
    text = NEXT_PHASE_PLAN.read_text(encoding="utf-8")
    missing: list[str] = []
    for ref in _markdown_citations(text):
        path = _resolve_cited_markdown(ref)
        if not path.is_file():
            missing.append(ref)
    assert not missing, "docs/NEXT_PHASE_PLAN.md cites missing markdown files: " + ", ".join(
        f"`{m}`" for m in missing
    )
