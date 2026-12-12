from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LLM_SLOTS_PATH = REPO_ROOT / "config" / "llm_slots.json"
LEGACY_OPENAI_PIN = "gpt-5.2"
NOT_A_PIN_MARKER = "model-pin: not-a-pin"


def _lines_with_legacy_openai_pin() -> list[str]:
    text = LLM_SLOTS_PATH.read_text(encoding="utf-8")
    return [line for line in text.splitlines() if LEGACY_OPENAI_PIN in line]


def test_llm_slots_has_no_stale_openai_pin_without_not_a_pin_marker() -> None:
    """Acceptance: grep -nF 'gpt-5.2' config/llm_slots.json (only not-a-pin lines allowed)."""
    stale_lines = [line for line in _lines_with_legacy_openai_pin() if NOT_A_PIN_MARKER not in line]
    assert stale_lines == [], (
        "config/llm_slots.json lines containing gpt-5.2 must include "
        f"'{NOT_A_PIN_MARKER}' or be removed"
    )


def test_llm_slots_slot1_openai_uses_current_catalog_pin() -> None:
    data = json.loads(LLM_SLOTS_PATH.read_text(encoding="utf-8"))
    slots = data.get("slots") or []
    assert slots, "expected at least one slot in config/llm_slots.json"
    slot1 = slots[0]
    assert slot1.get("provider") == "openai"
    assert slot1.get("model") == "gpt-5.5"
