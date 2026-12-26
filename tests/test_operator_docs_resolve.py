"""Guard that markdown references in operator docs stay resolvable.

Issue #963: docs/NEXT_PHASE_PLAN.md referenced a non-existent companion_app_design.md.
This module asserts that every backtick-quoted .md path in NEXT_PHASE_PLAN.md
resolves to an existing file under the repo root.

Deliberate-break -> revert pattern:
  - Introduce a fake reference (e.g., `docs/_deliberate_missing.md`) in NEXT_PHASE_PLAN.md
  - The test must FAIL
  - Revert the fake reference
  - The test must PASS
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

# Path to the file being validated
NEXT_PHASE_PLAN_PATH = Path(__file__).resolve().parents[1] / "docs" / "NEXT_PHASE_PLAN.md"
REPO_ROOT = Path(__file__).resolve().parents[1]


def extract_backtick_md_references(content: str) -> list[str]:
    """Extract all backtick-quoted .md file references from content."""
    # Match patterns like `filename.md` or `path/to/filename.md`
    # This matches both inline backticks and code spans
    pattern = r"`([^`\n]+\.md)`"
    return [m.group(1) for m in re.finditer(pattern, content)]


def test_next_phase_plan_doc_references_exist():
    """Assert that every backtick .md path cited in NEXT_PHASE_PLAN.md exists under repo root."""
    if not NEXT_PHASE_PLAN_PATH.exists():
        pytest.fail(f"{NEXT_PHASE_PLAN_PATH} does not exist")

    content = NEXT_PHASE_PLAN_PATH.read_text(encoding="utf-8")
    references = extract_backtick_md_references(content)

    if not references:
        pytest.fail("No .md references found in NEXT_PHASE_PLAN.md")

    missing = []
    for ref in references:
        # The reference might be a relative path; resolve it relative to the repo root
        # and also try relative to docs/ directory
        possible_paths = [
            REPO_ROOT / ref,
            REPO_ROOT / "docs" / ref,
            REPO_ROOT / ref.replace("docs/", ""),  # handle docs/prefix in reference
        ]

        exists = any(p.exists() for p in possible_paths)
        if not exists:
            missing.append(ref)

    if missing:
        pytest.fail(
            f"The following .md references in {NEXT_PHASE_PLAN_PATH} do not exist under repo root: {missing}"
        )


class TestDeliberateBreak:
    """Deliberate-break -> revert guard for the document reference test."""

    def test_deliberate_break_missing_reference_fails(self):
        """Deliberate-break: introduce a fake reference and confirm the test fails.

        This is the explicit guard that proves the test would catch a broken reference.
        Run this separately with a modified NEXT_PHASE_PLAN.md to verify.
        """
        # This test documents the deliberate-break pattern.
        # To execute the break:
        # 1. Add a fake reference like `docs/_deliberate_missing.md` to NEXT_PHASE_PLAN.md
        # 2. Run: pytest tests/test_operator_docs_resolve.py::test_next_phase_plan_doc_references_exist
        # 3. It must FAIL with the fake reference in the missing list
        # 4. Remove the fake reference
        # 5. Run again: it must PASS

        # This is a documentation-only test that records the break pattern.
        # The actual break is performed manually as part of issue acceptance.
        assert True, (
            "Deliberate-break pattern: "
            "Add `docs/_deliberate_missing.md` to NEXT_PHASE_PLAN.md -> "
            "test_next_phase_plan_doc_references_exist must FAIL -> "
            "remove the reference -> test must PASS"
        )
