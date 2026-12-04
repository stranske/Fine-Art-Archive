"""Inventory and contract parsing for registered FastAPI routes."""

from __future__ import annotations

import re
from pathlib import Path

_SKIP_METHODS = frozenset({"HEAD", "OPTIONS"})
_ROUTE_METHOD_RE = re.compile(
    r"`(GET|POST|PUT|PATCH|DELETE)\s+(/[^`]+)`",
    re.IGNORECASE,
)


def collect_registered_routes(app) -> frozenset[tuple[str, str]]:
    """Return every HTTP method and path template registered on ``app``."""
    routes: set[tuple[str, str]] = set()
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not methods or not path:
            continue
        for method in methods:
            if method in _SKIP_METHODS:
                continue
            routes.add((method.upper(), path))
    return frozenset(routes)


def normalize_path_template(path: str) -> str:
    """Treat distinct FastAPI parameter names as the same contract surface."""
    return re.sub(r"\{[^}]+\}", "{}", path)


def parse_contract_routes(contract_text: str) -> frozenset[tuple[str, str]]:
    """Extract ``METHOD /path`` pairs from ``docs/PRODUCT_CONTRACT.md`` prose."""
    found: set[tuple[str, str]] = set()
    for method, path in _ROUTE_METHOD_RE.findall(contract_text):
        found.add((method.upper(), normalize_path_template(path.strip())))
    return frozenset(found)


def route_documented_in_contract(
    method: str,
    path: str,
    contract_routes: frozenset[tuple[str, str]],
) -> bool:
    return (method.upper(), normalize_path_template(path)) in contract_routes


def load_product_contract_routes(repo_root: Path | None = None) -> frozenset[tuple[str, str]]:
    root = repo_root or Path(__file__).resolve().parents[3]
    text = (root / "docs" / "PRODUCT_CONTRACT.md").read_text(encoding="utf-8")
    return parse_contract_routes(text)
