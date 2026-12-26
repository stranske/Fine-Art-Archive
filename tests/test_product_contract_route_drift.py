"""Executable guard that user-facing API routes stay listed in PRODUCT_CONTRACT.

Audit context (#935): rating and review actions were registered and exercised by
acceptance tests while ``docs/PRODUCT_CONTRACT.md`` still described only the five
original journeys. The drift these tests guard is "contract is silent about a
route the suite already treats as product", not "the route exists".

Focused verification for rating/review contract drift (override default cov on ``src``)::

    pytest -q tests/test_healthz_manifest_drift.py tests/test_acquisition_review.py \\
        tests/test_product_contract_route_drift.py -m "not slow" -o addopts= \\
        --cov=fine_art_archive.api.route_inventory --cov-report=term-missing \\
        --cov-fail-under=100
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from fine_art_archive.api.main import HTMX_VERSION, app
from fine_art_archive.api.route_inventory import (
    assert_internal_exemptions,
    collect_registered_routes,
    load_product_contract_routes,
    normalize_path_template,
    parse_contract_routes,
    route_documented_in_contract,
    undocumented_exercised_routes,
)

# Acceptance modules cited in PRODUCT_CONTRACT C6–C8 (issue #935 evidence probes).
_CONTRACT_PROBE_TESTS: dict[str, tuple[str, ...]] = {
    "C6": ("tests/test_companion_app_api.py", "tests/test_api_delivery_boundaries.py"),
    "C7": ("tests/test_acquisition_review.py",),
    "C8": (
        "tests/test_review_gates.py",
        "tests/test_variant_candidate_path_confinement.py",
    ),
    "C9": ("tests/test_preference_comparisons.py",),
}

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "docs" / "PRODUCT_CONTRACT.md"

# Keepalive/issue #935 focused slice: healthz drift pattern + C7 evidence + this guard.
FOCUSED_PRODUCT_CONTRACT_PYTEST_MODULES: tuple[str, ...] = (
    "tests/test_healthz_manifest_drift.py",
    "tests/test_acquisition_review.py",
    "tests/test_product_contract_route_drift.py",
)

# C7 journeys (autonomous acquisition review); exercised in acquisition_review tests.
C7_EXERCISED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/acquisitions"),
        ("POST", "/works/{work_id}/acquisition_review"),
    }
)
ACQUISITION_REVIEW_EVIDENCE = ROOT / "tests" / "test_acquisition_review.py"

C9_EXERCISED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/preference/comparisons/next"),
        ("POST", "/preference/comparisons"),
        ("GET", "/preference/comparisons/summary"),
    }
)
PREFERENCE_COMPARISONS_EVIDENCE = ROOT / "tests" / "test_preference_comparisons.py"

C6_EXERCISED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/rating_taxonomy"),
        ("POST", "/works/{work_id}/rate"),
        ("GET", "/works/{work_id}/ratings"),
        ("GET", "/ratings/recent"),
        ("GET", "/ratings/summary"),
    }
)
COMPANION_APP_API_EVIDENCE = ROOT / "tests" / "test_companion_app_api.py"
API_DELIVERY_BOUNDARIES_EVIDENCE = ROOT / "tests" / "test_api_delivery_boundaries.py"
REVIEW_GATES_EVIDENCE = ROOT / "tests" / "test_review_gates.py"
VARIANT_CANDIDATE_EVIDENCE = ROOT / "tests" / "test_variant_candidate_path_confinement.py"

# Inventory of every method/path pair on ``main.app``. Update when adding routes.
REGISTERED_ROUTE_INVENTORY: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/"),
        ("GET", "/acquisitions"),
        ("GET", "/artists"),
        ("POST", "/debug/log"),
        ("POST", "/preference/comparisons"),
        ("GET", "/docs"),
        ("GET", "/docs/oauth2-redirect"),
        ("GET", "/dossiers"),
        ("GET", "/eink/facets"),
        ("POST", "/eink/playlist/export"),
        ("POST", "/eink/playlist/preview"),
        ("GET", "/eink/playlists"),
        ("POST", "/eink/playlists"),
        ("DELETE", "/eink/playlists/{playlist_id}"),
        ("GET", "/eink/targets"),
        ("GET", "/feed/{playlist_id}/current"),
        ("GET", "/feed/{playlist_id}/image/{index}"),
        ("GET", "/feed/{playlist_id}/manifest.json"),
        ("GET", "/feed/{playlist_id}/next"),
        ("GET", "/healthz"),
        ("GET", "/openapi.json"),
        ("GET", "/queues"),
        ("GET", "/queues/{name}"),
        ("GET", "/rating_taxonomy"),
        ("GET", "/ratings/recent"),
        ("GET", "/ratings/summary"),
        ("GET", "/preference/comparisons/next"),
        ("GET", "/preference/comparisons/summary"),
        ("GET", "/redoc"),
        ("GET", "/review"),
        ("GET", "/review/artists"),
        ("POST", "/review/artists/{artist_qid}/decision"),
        ("GET", "/review/candidate/{qid}/image"),
        ("GET", "/review/works"),
        ("POST", "/review/works/{work_qid}/decision"),
        ("GET", "/review/{gate_name}"),
        ("GET", f"/ui/vendor/htmx-{HTMX_VERSION}.min.js"),
        ("GET", "/variant_upgrades"),
        ("GET", "/variant_upgrades/{existing_wid}/candidate_image"),
        ("POST", "/variant_upgrades/{existing_wid}/decision"),
        ("GET", "/works"),
        ("GET", "/works/{work_id}"),
        ("POST", "/works/{work_id}/acquisition_review"),
        ("GET", "/works/{work_id}/deepzoom"),
        ("GET", "/works/{work_id}/dossier"),
        ("GET", "/works/{work_id}/dz/{layer}/{level}/{tile}"),
        ("GET", "/works/{work_id}/eink_preview"),
        ("GET", "/works/{work_id}/full"),
        ("GET", "/works/{work_id}/image"),
        ("GET", "/works/{work_id}/modality/{modality}/image"),
        ("POST", "/works/{work_id}/propose_tags"),
        ("POST", "/works/{work_id}/rate"),
        ("GET", "/works/{work_id}/ratings"),
        ("GET", "/works/{work_id}/research"),
        ("POST", "/works/{work_id}/research_request"),
        ("POST", "/works/{work_id}/subject_action"),
        ("GET", "/works/{work_path:path}"),
        ("POST", "/works/{work_path:path}"),
    }
)

# Routes the acceptance suite exercises as owner-facing product journeys (#935).
EXERCISED_USER_FACING_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # C1–C3: browse, e-ink preview and playlist surfaces already named in the contract
        ("GET", "/works/{work_id}/eink_preview"),
        ("POST", "/eink/playlists"),
        # C5: companion and feed surfaces
        ("GET", "/healthz"),
        ("GET", "/works"),
        ("GET", "/feed/{playlist_id}/next"),
        # C6: rating surfaces
        ("GET", "/rating_taxonomy"),
        ("POST", "/works/{work_id}/rate"),
        ("GET", "/works/{work_id}/ratings"),
        ("GET", "/ratings/recent"),
        ("GET", "/ratings/summary"),
        # C7: acquisition review surfaces
        ("GET", "/acquisitions"),
        ("POST", "/works/{work_id}/acquisition_review"),
        # C9: pairwise preference comparisons
        ("GET", "/preference/comparisons/next"),
        ("POST", "/preference/comparisons"),
        ("GET", "/preference/comparisons/summary"),
        # C8: review gates
        ("GET", "/review"),
        ("GET", "/review/{gate_name}"),
        ("GET", "/review/artists"),
        ("POST", "/review/artists/{artist_qid}/decision"),
        ("GET", "/review/candidate/{qid}/image"),
        ("GET", "/review/works"),
        ("POST", "/review/works/{work_qid}/decision"),
        ("GET", "/variant_upgrades"),
        ("POST", "/variant_upgrades/{existing_wid}/decision"),
        ("GET", "/variant_upgrades/{existing_wid}/candidate_image"),
    }
)

# Registered routes that are neither exercised product journeys nor internal
# exemptions: product surfaces the acceptance probes do not yet score.
OUT_OF_EXERCISED_SCOPE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/"),
        ("GET", "/artists"),
        ("GET", "/dossiers"),
        ("GET", "/eink/facets"),
        ("POST", "/eink/playlist/export"),
        ("POST", "/eink/playlist/preview"),
        ("GET", "/eink/playlists"),
        ("DELETE", "/eink/playlists/{playlist_id}"),
        ("GET", "/eink/targets"),
        ("GET", "/feed/{playlist_id}/current"),
        ("GET", "/feed/{playlist_id}/image/{index}"),
        ("GET", "/feed/{playlist_id}/manifest.json"),
        ("GET", "/queues"),
        ("GET", "/queues/{name}"),
        ("GET", "/works/{work_id}"),
        ("GET", "/works/{work_id}/deepzoom"),
        ("GET", "/works/{work_id}/dossier"),
        ("GET", "/works/{work_id}/dz/{layer}/{level}/{tile}"),
        ("GET", "/works/{work_id}/full"),
        ("GET", "/works/{work_id}/image"),
        ("GET", "/works/{work_id}/modality/{modality}/image"),
        ("POST", "/works/{work_id}/propose_tags"),
        ("GET", "/works/{work_id}/research"),
        ("POST", "/works/{work_id}/research_request"),
        ("POST", "/works/{work_id}/subject_action"),
    }
)

# Registered routes intentionally omitted from PRODUCT_CONTRACT scoring.
INTERNAL_ROUTE_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("GET", "/docs"): "FastAPI OpenAPI browser; framework surface, not a product journey",
    ("GET", "/docs/oauth2-redirect"): "FastAPI OAuth redirect helper; not served to owners",
    ("GET", "/openapi.json"): "Machine schema export; not a user-facing journey",
    ("GET", "/redoc"): "FastAPI ReDoc browser; framework surface, not a product journey",
    ("POST", "/debug/log"): "Companion client debug telemetry; not a curated product action",
    (
        "GET",
        f"/ui/vendor/htmx-{HTMX_VERSION}.min.js",
    ): "Pinned vendor bundle for the operator UI shell",
    (
        "GET",
        "/works/{work_path:path}",
    ): "Rejects illegal nested /works paths; confinement guard, not navigation",
    (
        "POST",
        "/works/{work_path:path}",
    ): "Rejects illegal nested /works POSTs; confinement guard, not curation",
}


def _assert_exercised_routes_documented(
    exercised: frozenset[tuple[str, str]],
    contract_routes: frozenset[tuple[str, str]],
) -> None:
    missing = undocumented_exercised_routes(exercised, contract_routes)
    assert (
        not missing
    ), "exercised user-facing routes missing from docs/PRODUCT_CONTRACT.md: " + ", ".join(
        f"{method} {path}" for method, path in missing
    )


def _assert_routes_classified(
    registered: frozenset[tuple[str, str]],
    exercised: frozenset[tuple[str, str]],
    exempt: frozenset[tuple[str, str]],
    out_of_scope: frozenset[tuple[str, str]],
) -> None:
    dispositions = {"exercised": exercised, "exempt": exempt, "out_of_scope": out_of_scope}
    names = sorted(dispositions)
    for i, left in enumerate(names):
        for right in names[i + 1 :]:
            overlap = dispositions[left] & dispositions[right]
            assert not overlap, f"routes in both {left} and {right}: " + ", ".join(
                f"{method} {path}" for method, path in sorted(overlap)
            )
    unclassified = registered - exercised - exempt - out_of_scope
    assert not unclassified, "registered routes without a disposition: " + ", ".join(
        f"{method} {path}" for method, path in sorted(unclassified)
    )
    stale = (exercised | exempt | out_of_scope) - registered
    assert not stale, "classified routes not registered: " + ", ".join(
        f"{method} {path}" for method, path in sorted(stale)
    )


_OPENAPI_HTTP_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
)


def _openapi_registered_method_count(schema: dict[str, Any]) -> int:
    return sum(
        1
        for path_item in schema["paths"].values()
        for method in path_item
        if method in _OPENAPI_HTTP_METHODS
    )


def _openapi_operation_ids(schema: dict[str, Any]) -> list[str]:
    return [
        op["operationId"]
        for path_item in schema["paths"].values()
        for method, op in path_item.items()
        if method in _OPENAPI_HTTP_METHODS
    ]


def test_openapi_operation_ids_are_unique() -> None:
    schema = app.openapi()
    method_count = _openapi_registered_method_count(schema)
    ids = _openapi_operation_ids(schema)
    assert len(set(ids)) == method_count, (
        "operationId set size must equal registered OpenAPI methods "
        f"(methods={method_count}, ids={len(ids)}, unique={len(set(ids))})"
    )


def test_focused_product_contract_pytest_modules_exist() -> None:
    for rel in FOCUSED_PRODUCT_CONTRACT_PYTEST_MODULES:
        assert (ROOT / rel).is_file(), f"missing focused pytest module {rel}"


def test_registered_route_inventory_matches_app() -> None:
    """New routes on ``main.app`` must update REGISTERED_ROUTE_INVENTORY."""
    live = collect_registered_routes(app)
    assert live == REGISTERED_ROUTE_INVENTORY, (
        "app route inventory drift: "
        f"only on app {sorted(live - REGISTERED_ROUTE_INVENTORY)}; "
        f"only in inventory {sorted(REGISTERED_ROUTE_INVENTORY - live)}"
    )


def test_exercised_user_facing_routes_documented_in_product_contract() -> None:
    contract_routes = load_product_contract_routes(ROOT)
    _assert_exercised_routes_documented(EXERCISED_USER_FACING_ROUTES, contract_routes)


def test_undocumented_exercised_route_would_fail() -> None:
    """Deliberate-break guard: the contract check must not be a no-op."""
    contract_routes = load_product_contract_routes(ROOT)
    with pytest.raises(AssertionError, match="missing from docs/PRODUCT_CONTRACT"):
        _assert_exercised_routes_documented(
            EXERCISED_USER_FACING_ROUTES | {("GET", "/__contract_guard_probe__")},
            contract_routes,
        )


def test_real_exercised_rating_route_requires_contract_entry() -> None:
    """Deliberate-break on a shipped journey: C6 rating must stay in PRODUCT_CONTRACT."""
    rate_route = ("POST", "/works/{work_id}/rate")
    assert rate_route in EXERCISED_USER_FACING_ROUTES
    contract_routes = load_product_contract_routes(ROOT)
    normalized = (rate_route[0], normalize_path_template(rate_route[1]))
    assert normalized in contract_routes
    stripped = contract_routes - {normalized}
    with pytest.raises(AssertionError, match=r"POST /works/\{work_id\}/rate"):
        _assert_exercised_routes_documented(frozenset({rate_route}), stripped)


def test_internal_route_exemptions_are_registered_and_named() -> None:
    live = collect_registered_routes(app)
    assert_internal_exemptions(INTERNAL_ROUTE_EXEMPTIONS, live)


def test_exempt_internal_routes_allowed_without_contract_rows() -> None:
    """Framework and confinement routes stay registered but need no PRODUCT_CONTRACT line."""
    contract_routes = load_product_contract_routes(ROOT)
    for route in INTERNAL_ROUTE_EXEMPTIONS:
        assert route in REGISTERED_ROUTE_INVENTORY
        assert not route_documented_in_contract(
            route[0], route[1], contract_routes
        ), f"exempt route {route[0]} {route[1]} should not require a contract row"


def test_blank_exemption_reason_rejected() -> None:
    live = collect_registered_routes(app)
    bad = dict(INTERNAL_ROUTE_EXEMPTIONS)
    bad[("GET", "/openapi.json")] = "   "
    with pytest.raises(AssertionError, match="must name why it is omitted"):
        assert_internal_exemptions(bad, live)


def test_assert_internal_exemptions_rejects_unregistered_route() -> None:
    live = collect_registered_routes(app)
    bogus = {("PATCH", "/not-on-app"): "should not be listed"}
    with pytest.raises(AssertionError, match="is not a registered route"):
        assert_internal_exemptions(bogus, live)


def test_internal_exempt_routes_are_not_exercised_product_journeys() -> None:
    """Exempt surfaces stay out of the exercised inventory the contract gate enforces."""
    overlap = frozenset(INTERNAL_ROUTE_EXEMPTIONS) & EXERCISED_USER_FACING_ROUTES
    assert (
        not overlap
    ), "internal exemptions must not be scored as exercised journeys: " + ", ".join(
        f"{method} {path}" for method, path in sorted(overlap)
    )


def test_undocumented_exercised_routes_lists_only_missing_surfaces() -> None:
    contract = frozenset({("GET", "/healthz")})
    exercised = frozenset({("GET", "/healthz"), ("POST", "/works/{}/rate")})
    assert undocumented_exercised_routes(exercised, contract) == [("POST", "/works/{}/rate")]


def test_normalize_path_template_aliases_parameter_names() -> None:
    assert normalize_path_template("/review/works/{work_qid}/decision") == normalize_path_template(
        "/review/works/{qid}/decision"
    )


def test_parse_contract_routes_reads_backtick_method_paths() -> None:
    snippet = "probe | `POST /works/{work_id}/rate`; `GET /ratings/recent` |"
    routes = parse_contract_routes(snippet)
    assert ("POST", "/works/{}/rate") in routes
    assert ("GET", "/ratings/recent") in routes


def test_preference_comparisons_evidence_exercises_c9_contract_routes() -> None:
    assert C9_EXERCISED_ROUTES <= EXERCISED_USER_FACING_ROUTES
    text = PREFERENCE_COMPARISONS_EVIDENCE.read_text(encoding="utf-8")
    assert re.search(r"""/preference/comparisons/next""", text)
    assert re.search(r"""/preference/comparisons/summary""", text)
    assert re.search(r"""/preference/comparisons""", text)


def test_preference_c9_exercised_routes_require_contract_entry() -> None:
    """Deliberate-break on C9: preference comparison surfaces must stay in PRODUCT_CONTRACT."""
    contract_routes = load_product_contract_routes(ROOT)
    for method, path in sorted(C9_EXERCISED_ROUTES):
        route = (method, path)
        normalized = (method, normalize_path_template(path))
        assert normalized in contract_routes, f"{method} {path} missing from PRODUCT_CONTRACT"
        stripped = contract_routes - {normalized}
        with pytest.raises(AssertionError, match=re.escape(f"{method} {path}")):
            _assert_exercised_routes_documented(frozenset({route}), stripped)


def test_acquisition_review_evidence_exercises_c7_contract_routes() -> None:
    """C7 cites ``tests/test_acquisition_review.py``; it must call every C7 surface."""
    assert C7_EXERCISED_ROUTES <= EXERCISED_USER_FACING_ROUTES
    text = ACQUISITION_REVIEW_EVIDENCE.read_text(encoding="utf-8")
    assert re.search(
        r"""\.get\(\s*["']/acquisitions""", text
    ), "acquisition review evidence must list autonomous works via GET /acquisitions"
    assert re.search(
        r"""\.post\(\s*f?["']/works/[^"']+/acquisition_review""", text
    ), "acquisition review evidence must record owner review via POST /works/.../acquisition_review"


def test_companion_and_delivery_evidence_exercises_c6_contract_routes() -> None:
    """C6 probes must exercise every rating surface declared in PRODUCT_CONTRACT."""
    assert C6_EXERCISED_ROUTES <= EXERCISED_USER_FACING_ROUTES
    companion = COMPANION_APP_API_EVIDENCE.read_text(encoding="utf-8")
    assert re.search(r"""\.get\(\s*["']/rating_taxonomy""", companion)
    assert re.search(r"""["']/works/[^"']+/rate""", companion)
    assert re.search(r"""\.get\(\s*["']/works/[^"']+/ratings""", companion)
    assert re.search(r"""\.get\(\s*["']/ratings/summary""", companion)
    boundaries = API_DELIVERY_BOUNDARIES_EVIDENCE.read_text(encoding="utf-8")
    assert re.search(r"""\.get\(\s*["']/ratings/recent""", boundaries)


def test_review_gate_evidence_exercises_c8_contract_surfaces() -> None:
    """C8 cited pytest modules must exercise the review and variant paths they claim."""
    gates = REVIEW_GATES_EVIDENCE.read_text(encoding="utf-8")
    assert re.search(r"""\.get\(\s*["']/review["']""", gates)
    assert re.search(r"""\.get\(\s*["']/review/artists""", gates)
    assert re.search(r"""\.get\(\s*["']/review/candidate/""", gates)
    assert re.search(r"""\.get\(\s*["']/review/works""", gates)
    assert re.search(r"""\.post\(\s*["']/review/works/""", gates)
    variant = VARIANT_CANDIDATE_EVIDENCE.read_text(encoding="utf-8")
    assert re.search(r"""/variant_upgrades/[^"']+/candidate_image""", variant)


def test_rating_and_review_probes_reference_acceptance_tests() -> None:
    """C6–C8 probes must point at concrete pytest modules that exist."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    for row_id, required_modules in _CONTRACT_PROBE_TESTS.items():
        match = re.search(
            rf"\|\s*{row_id}\s*\|[^\n]+\n",
            text,
        )
        assert match, f"missing PRODUCT_CONTRACT row {row_id}"
        row = match.group(0)
        cited = re.findall(r"tests/[\w./_-]+\.py", row)
        assert cited, f"{row_id} probe must cite at least one tests/*.py module"
        for path in cited:
            assert (ROOT / path).is_file(), f"{row_id} cites missing test module {path}"
        for path in required_modules:
            assert (
                path in cited
            ), f"{row_id} must cite {path} (acquisition/review rating evidence probe)"


def test_collect_registered_routes_ignores_incomplete_route_objects() -> None:
    """Routes without methods or path never pollute the inventory (HEAD/OPTIONS skipped)."""

    class _BareRoute:
        pass

    class _HeadOnly:
        methods = {"HEAD", "OPTIONS"}
        path = "/telemetry-only"

    routes = collect_registered_routes(type("App", (), {"routes": [_BareRoute(), _HeadOnly()]}))
    assert routes == frozenset()


def test_exercised_c5_healthz_route_requires_contract_entry() -> None:
    """Deliberate-break on a C5 journey outside C6–C8: healthz must stay in PRODUCT_CONTRACT."""
    healthz_route = ("GET", "/healthz")
    assert healthz_route in EXERCISED_USER_FACING_ROUTES
    contract_routes = load_product_contract_routes(ROOT)
    normalized = (healthz_route[0], normalize_path_template(healthz_route[1]))
    assert normalized in contract_routes
    stripped = contract_routes - {normalized}
    with pytest.raises(AssertionError, match=r"GET /healthz"):
        _assert_exercised_routes_documented(frozenset({healthz_route}), stripped)


def test_every_registered_route_has_one_disposition() -> None:
    live = collect_registered_routes(app)
    assert live >= EXERCISED_USER_FACING_ROUTES
    _assert_routes_classified(
        live,
        EXERCISED_USER_FACING_ROUTES,
        frozenset(INTERNAL_ROUTE_EXEMPTIONS),
        OUT_OF_EXERCISED_SCOPE_ROUTES,
    )


def test_route_only_in_registered_inventory_fails_classification() -> None:
    """A route added to the snapshot without a disposition must fail classification."""
    with pytest.raises(AssertionError, match=r"without a disposition: GET /__new_route__"):
        _assert_routes_classified(
            REGISTERED_ROUTE_INVENTORY | {("GET", "/__new_route__")},
            EXERCISED_USER_FACING_ROUTES,
            frozenset(INTERNAL_ROUTE_EXEMPTIONS),
            OUT_OF_EXERCISED_SCOPE_ROUTES,
        )


def test_overlapping_dispositions_fail_classification() -> None:
    with pytest.raises(AssertionError, match=r"routes in both exempt and out_of_scope: GET /docs"):
        _assert_routes_classified(
            REGISTERED_ROUTE_INVENTORY,
            EXERCISED_USER_FACING_ROUTES,
            frozenset(INTERNAL_ROUTE_EXEMPTIONS),
            OUT_OF_EXERCISED_SCOPE_ROUTES | {("GET", "/docs")},
        )


def test_unregistered_classified_route_fails_classification() -> None:
    with pytest.raises(AssertionError, match=r"classified routes not registered: GET /gone"):
        _assert_routes_classified(
            REGISTERED_ROUTE_INVENTORY,
            EXERCISED_USER_FACING_ROUTES | {("GET", "/gone")},
            frozenset(INTERNAL_ROUTE_EXEMPTIONS),
            OUT_OF_EXERCISED_SCOPE_ROUTES,
        )
