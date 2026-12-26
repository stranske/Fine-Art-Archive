"""Guards that operator-facing plan docs cite markdown files that exist in-tree.

Focused verification (issue #963)::

    pytest tests/test_operator_docs_resolve.py::test_next_phase_plan_doc_references_exist \\
        -q --no-cov -m "not slow"

Deliberate-break: append a line citing ``docs/_deliberate_missing.md`` in
``docs/NEXT_PHASE_PLAN.md``; the named test must fail; revert the edit.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NEXT_PHASE_PLAN = ROOT / "docs" / "NEXT_PHASE_PLAN.md"
COMPANION_APP_DESIGN = ROOT / "docs" / "companion_app_design.md"

# Phase D bullets in NEXT_PHASE_PLAN.md: Focus mode, two-axis rating, queues, depth-ladder.
_PHASE_D_DESIGN_HEADINGS: tuple[str, ...] = (
    "## Focus mode",
    "## Two-axis rating",
    "## Queues",
    "## Depth ladder",
)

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


def _missing_markdown_citations(markdown: str) -> list[str]:
    """Backtick ``*.md`` paths in *markdown* that do not resolve to a file under ROOT."""
    missing: list[str] = []
    for ref in _markdown_citations(markdown):
        path = _resolve_cited_markdown(ref)
        if not path.is_file() or not path.resolve().is_relative_to(ROOT.resolve()):
            missing.append(ref)
    return missing


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see `docs/foo.md` and `bar.md`", ["docs/foo.md", "bar.md"]),
        ("no citations here", []),
        ("`README.md` only", ["README.md"]),
    ],
)
def test_markdown_citations_parses_backtick_paths(text: str, expected: list[str]) -> None:
    assert _markdown_citations(text) == expected


def test_resolve_cited_markdown_prefers_repo_root_then_docs() -> None:
    assert _resolve_cited_markdown("docs/companion_app_design.md").is_file()
    assert _resolve_cited_markdown("docs/NONEXISTENT_guard_test_only.md").name == (
        "NONEXISTENT_guard_test_only.md"
    )


def test_next_phase_plan_doc_references_exist() -> None:
    """Every backtick ``*.md`` path in NEXT_PHASE_PLAN.md exists under the repo root."""
    text = NEXT_PHASE_PLAN.read_text(encoding="utf-8")
    missing = _missing_markdown_citations(text)
    assert not missing, "docs/NEXT_PHASE_PLAN.md cites missing markdown files: " + ", ".join(
        f"`{m}`" for m in missing
    )


def test_next_phase_plan_cites_companion_app_design_under_docs() -> None:
    """Phase D bullet must keep pointing at the in-repo companion design spec (#963)."""
    text = NEXT_PHASE_PLAN.read_text(encoding="utf-8")
    cites = _markdown_citations(text)
    assert "docs/companion_app_design.md" in cites
    assert _resolve_cited_markdown("docs/companion_app_design.md") == COMPANION_APP_DESIGN


def test_missing_markdown_citations_flags_deliberate_break_reference() -> None:
    """Acceptance (#963): fake ``docs/_deliberate_missing.md`` citation is reported missing."""
    text = "Phase D: see `docs/_deliberate_missing.md`.\n"
    assert _missing_markdown_citations(text) == ["docs/_deliberate_missing.md"]


def test_next_phase_plan_doc_references_exist_fails_when_plan_injects_missing_path() -> None:
    """Same assertion path as ``test_next_phase_plan_doc_references_exist`` after deliberate-break."""
    text = (
        NEXT_PHASE_PLAN.read_text(encoding="utf-8")
        + "\n- Deliberate-break check: see `docs/_deliberate_missing.md`.\n"
    )
    missing = _missing_markdown_citations(text)
    assert missing == ["docs/_deliberate_missing.md"]


def test_companion_app_design_covers_phase_d_sections() -> None:
    """NEXT_PHASE_PLAN Phase D cites a design doc with Focus, rating, queues, depth-ladder."""
    text = COMPANION_APP_DESIGN.read_text(encoding="utf-8")
    missing = [h for h in _PHASE_D_DESIGN_HEADINGS if h not in text]
    assert not missing, "docs/companion_app_design.md missing sections: " + ", ".join(missing)
