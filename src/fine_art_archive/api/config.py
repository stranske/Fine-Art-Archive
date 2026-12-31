"""Configuration helpers for the companion API."""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default.expanduser()

    path = Path(raw).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


DEFAULT_ART_WORKS_ROOT = (
    Path.home() / "Library" / "CloudStorage" / "Dropbox" / "Pictures" / "Art" / "works"
)

_DEFAULT_WORKSPACE_REL = (
    Path("Library") / "CloudStorage" / "Dropbox" / "Pictures" / "Claude Project"
)
DEFAULT_WORKSPACE = Path.home() / _DEFAULT_WORKSPACE_REL
_IMPORT_DEFAULT_WORKSPACE = DEFAULT_WORKSPACE

RATINGS_LOG_FILENAME = "ratings_log.jsonl"
PAIRWISE_COMPARISONS_FILENAME = "pairwise_comparisons.jsonl"
LEGACY_CHECKOUT_RATINGS_LOG = REPO_ROOT / "data" / RATINGS_LOG_FILENAME
LEGACY_CHECKOUT_PREFERENCE_COMPARISONS = REPO_ROOT / "data" / "preference_comparisons.jsonl"


def workspace_dir() -> Path:
    """Resolve the operational workspace root: FAA_WORKSPACE, then DEFAULT_WORKSPACE."""
    default = (
        DEFAULT_WORKSPACE
        if DEFAULT_WORKSPACE != _IMPORT_DEFAULT_WORKSPACE
        else Path.home() / _DEFAULT_WORKSPACE_REL
    )
    return env_path("FAA_WORKSPACE", default)


def resolve_history_path(env_var: str, filename: str) -> Path:
    """Resolve a workspace history log path with uniform precedence.

    Precedence:
    1. Explicit ``env_var`` (e.g. ``FAA_RATINGS_LOG`` / ``FAA_PREFERENCE_COMPARISONS``)
    2. ``FAA_WORKSPACE`` / ``data`` / ``filename``
    3. ``DEFAULT_WORKSPACE`` / ``data`` / ``filename``
    """
    return env_path(env_var, workspace_dir() / "data" / filename)


def ratings_log_path() -> Path:
    """Resolve the ratings event log path."""
    return resolve_history_path("FAA_RATINGS_LOG", RATINGS_LOG_FILENAME)


def preference_comparisons_path() -> Path:
    """Resolve the pairwise preference comparisons log path."""
    return resolve_history_path("FAA_PREFERENCE_COMPARISONS", PAIRWISE_COMPARISONS_FILENAME)
