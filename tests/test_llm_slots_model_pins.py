from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import llm_registry
from tools.llm_registry import (
    ENV_MODEL_REGISTRY_CONFIG,
    ENV_SLOT_CONFIG,
    SlotDefinition,
    load_slot_config,
    select_model_for_profile,
)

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


def test_llm_slots_slot1_has_requested_openai_pin() -> None:
    data = json.loads(LLM_SLOTS_PATH.read_text(encoding="utf-8"))
    slots = data.get("slots") or []
    assert slots, "expected at least one slot in config/llm_slots.json"
    slot1 = slots[0]
    assert slot1.get("provider") == "openai"
    assert slot1.get("model") == "gpt-5.5"


def test_bundled_openai_slot_uses_reviewed_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ENV_SLOT_CONFIG, raising=False)
    monkeypatch.delenv(ENV_MODEL_REGISTRY_CONFIG, raising=False)

    data = json.loads(LLM_SLOTS_PATH.read_text(encoding="utf-8"))
    slot_name = "bundled-openai"
    data["slots"][0]["name"] = slot_name
    bundled_config = tmp_path / LLM_SLOTS_PATH.name
    bundled_config.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(llm_registry, "DEFAULT_SLOT_CONFIG_PATH", bundled_config)

    reviewed_model = select_model_for_profile(provider="openai")
    assert reviewed_model, "expected a reviewed OpenAI selection in the bundled registry"

    slots = load_slot_config()
    assert slots, "expected the bundled config to resolve at least one slot"
    assert slots[0] == SlotDefinition(name=slot_name, provider="openai", model=reviewed_model)
