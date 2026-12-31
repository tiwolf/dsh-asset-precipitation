"""Step-7 regression tests for dashboard RBAC scoping, cache invalidation and pagination."""

from __future__ import annotations

from test_dashboard import (
    MAINTAINERS,
    MEMBERS,
    NOW,
    make_api,
    make_asset,
    make_record,
    make_review,
)

from core.models import UserRole


def test_cache_key_invalidates_on_rbac_revision_bump():
    assets = [
        make_asset(tool_id="ast_a", name="tool_a", namespace="ns_a"),
        make_asset(tool_id="ast_b", name="tool_b", namespace="ns_b", owner_id="other-user"),
    ]
    api = make_api(assets, [], role_users=MAINTAINERS + MEMBERS)
    before = api.handle("GET", "/api/v1/dashboard/overview", {"actor": "member-a"})
    assert before.status == 200
    assert before.body["kpis"]["cumulative_assets"] == 1
    # The same actor is promoted to Maintainer: scope widens, cache must miss.
    api._rbac.register_user("member-a", UserRole.MAINTAINER, {"ns_a", "ns_b"})
    after = api.handle("GET", "/api/v1/dashboard/overview", {"actor": "member-a"})
    assert after.body["kpis"]["cumulative_assets"] == 2


def test_member_cannot_trigger_callback_on_other_namespace_review():
    api = make_api(
        [make_asset(tool_id="ast_a", name="tool_a", namespace="ns_a")],
        [],
        reviews=[make_review("rev_b", namespace="ns_b", tool_id="ast_b")],
        role_users=MAINTAINERS + MEMBERS,
    )
    listing = api.handle("GET", "/api/v1/dashboard/reviews", {"actor": "member-a"})
    assert listing.status == 200
    assert all(row.get("can_review") is False for row in listing.body.get("rows", []))


def test_audit_search_reports_total_and_has_more():
    records = [make_record("TOOL_CAPTURED", NOW, tool_id="ast_a", namespace="ns_a") for _ in range(5)]
    api = make_api([], records, role_users=MAINTAINERS)
    page = api.handle(
        "GET", "/api/v1/dashboard/audit/search",
        {"actor": "maint-1", "limit": "2", "offset": "1"},
    )
    assert page.status == 200
    assert len(page.body["rows"]) == 2
    assert page.body["total"] == 5
    assert page.body["limit"] == 2 and page.body["offset"] == 1
    assert page.body["has_more"] is True
    bad = api.handle("GET", "/api/v1/dashboard/audit/search", {"actor": "maint-1", "limit": "0"})
    assert bad.status == 400
