"""Module 7 dashboard tests (Session 10, T7.1–T7.4).

Covers the pre-aggregation engine (KPIs, trends, leaderboard, lineage),
the RBAC-filtered REST facade (permission isolation, TTL cache, CSV
export escaping, review callbacks with conflict handling, asset status
transitions, audit search + hash-chain verification), the XSS-safety rule
of the frontend source, the stdlib HTTP server adapter, and the 100k-record
performance budget (cold aggregation < 10 s, cached response < 300 ms).
"""

from __future__ import annotations

import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from benchmarks.baseline_stubs import build_tool_asset
from core.models import (
    InvocationRecord,
    ReviewAction,
    ReviewEvent,
    ReviewEventType,
    SmokeTestResult,
    ToolAsset,
    ToolStatus,
    UserRole,
    Visibility,
)
from dashboard.api import (
    DashboardApi,
    StaticDataSource,
    escape_csv_cell,
    render_csv,
)
from dashboard.metrics import DashboardConfig, MetricsEngine
from dashboard.server import serve
from governance.audit import AuditWriter, RingBufferSink
from governance.rbac import RoleBasedAccessControl
from governance.review_workbench import InMemoryReviewStore, ReviewWorkbench

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
CODE_A = "def export_csv(rows):\n    return ','.join(rows)\n"


def make_asset(
    tool_id: str,
    name: str,
    namespace: str = "ns_a",
    version: str = "1.0.0",
    status: ToolStatus = ToolStatus.VERIFIED,
    parent_version: str | None = None,
    domain: str = "data_processing",
    owner_id: str = "member-a",
    visibility: Visibility = Visibility.TEAM,
    invoke_count: int = 0,
) -> ToolAsset:
    """Build one contract-valid asset with explicit dashboard-relevant fields."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace=namespace,
        name=name,
        version=version,
        summary=f"Exports {name} payloads as CSV rows.",
        code=CODE_A,
        domain=domain,
    )
    updates = {
        "status": status,
        "owner_id": owner_id,
        "visibility": visibility,
        "parent_version": parent_version,
    }
    asset = asset.model_copy(update=updates)
    if invoke_count:
        asset = asset.model_copy(
            update={"metrics": asset.metrics.model_copy(update={"invoke_count": invoke_count})}
        )
    return asset


def make_record(
    event_type: str,
    timestamp: datetime,
    tool_id: str | None = "ast_x",
    namespace: str | None = "ns_a",
    action: str | None = None,
    level: int | None = None,
    task_id: str | None = "task-1",
    user_id: str = "member-a",
    session_id: str | None = None,
    extra_detail: dict | None = None,
) -> dict:
    """Build one audit-record dict in AuditWriter.written_records() shape."""
    detail: dict = {"stage": event_type}
    if action is not None:
        detail["action"] = action
    if level is not None:
        detail["level"] = level
    if extra_detail is not None:
        detail.update(extra_detail)
    actor = {"user_id": user_id, "role": "Maintainer", "task_id": task_id}
    if session_id is not None:
        actor["session_id"] = session_id
    return {
        "audit_id": f"aud_{abs(hash((event_type, timestamp.isoformat()))) % 10**8:08d}",
        "prev_record_hash": "0" * 64,
        "record_hash": "0" * 64,
        "timestamp": timestamp.isoformat(),
        "event_type": event_type,
        "actor": actor,
        "target": {"tool_id": tool_id, "version": "1.0.0", "namespace": namespace},
        "sanitized_detail": detail,
    }


def make_invocation(
    tool_id: str = "ast_x",
    namespace: str = "ns_a",
    success: bool = True,
    tokens_saved: int = 100,
    timestamp: datetime | None = None,
    session_id: str | None = None,
) -> InvocationRecord:
    """Build one invocation record."""
    return InvocationRecord(
        tool_id=tool_id,
        namespace=namespace,
        task_id="task-1",
        user_id="member-a",
        session_id=session_id,
        success=success,
        tokens_saved=tokens_saved,
        timestamp=timestamp or NOW - timedelta(hours=1),
    )


def make_review(
    event_id: str = "rev_1",
    event_type: ReviewEventType = ReviewEventType.MERGE_CANDIDATE_CONFIRM,
    namespace: str = "ns_a",
    status: str = "open",
    detail: dict | None = None,
    tool_id: str = "ast_x",
) -> ReviewEvent:
    """Build one review event."""
    return ReviewEvent(
        event_id=event_id,
        event_type=event_type,
        tool_id=tool_id,
        namespace=namespace,
        detail=detail or {},
        status=status,
        created_at=NOW - timedelta(hours=2),
    )


class FrozenClock:
    """Injectable clock for cache/TTL and window-default tests."""

    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


class CountingEngine(MetricsEngine):
    """Engine that counts overview calls (cache-hit proof)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.overview_calls = 0

    def overview(self, *args, **kwargs):
        self.overview_calls += 1
        return super().overview(*args, **kwargs)


def make_api(
    assets=None,
    records=None,
    invocations=None,
    reviews=None,
    role_users=None,
    workbench=None,
    audit_writer=None,
    engine=None,
    clock=None,
    config=None,
) -> DashboardApi:
    """Assemble a DashboardApi with RBAC table and optional components."""
    rbac = RoleBasedAccessControl()
    for user_id, role, namespaces in role_users or []:
        rbac.register_user(user_id, role, namespaces)
    source = StaticDataSource(
        assets=assets,
        audit_records=records,
        invocations=invocations,
        review_events=reviews,
    )
    return DashboardApi(
        source,
        rbac,
        engine=engine,
        workbench=workbench,
        audit_writer=audit_writer,
        config=config,
        now_fn=clock or (lambda: NOW),
    )


MAINTAINERS = [("maint-1", UserRole.MAINTAINER, {"ns_a", "ns_b"})]
MEMBERS = [("member-a", UserRole.MEMBER, {"ns_a"})]


# ---------------------------------------------------------------------------
# Engine — overview KPIs
# ---------------------------------------------------------------------------


def test_overview_zero_state():
    """No data yields the standard zero-value structure (frontend never errors)."""
    engine = MetricsEngine(now_fn=lambda: NOW)
    overview = engine.overview([], [], [])
    assert overview.kpis.cumulative_assets == 0
    assert overview.kpis.reuse_rate is None
    assert overview.kpis.total_tool_calls == 0
    assert overview.kpis.tokens_saved == 0
    assert overview.kpis.dedup_intercepts == 0
    assert len(overview.kpis.status_distribution) == len(ToolStatus)
    assert all(item.count == 0 for item in overview.kpis.status_distribution)
    # 7d hourly window is zero-filled.
    assert overview.granularity == "hour"
    assert len(overview.trends) == 24 * 7
    assert all(p.new_generations == 0 and p.reuse_events == 0 for p in overview.trends)
    assert overview.domain_distribution == []
    assert overview.namespaces == []


def test_overview_kpis_and_dedup_levels():
    """KPIs compute reuse rate, tokens, work hours and per-level intercepts."""
    assets = [
        make_asset("ast_x", "export_csv", status=ToolStatus.VERIFIED),
        make_asset("ast_y", "parse_pdf", namespace="ns_a", status=ToolStatus.DRAFT),
    ]
    records = [
        make_record("TOOL_CAPTURED", NOW - timedelta(hours=3)),
        make_record("TOOL_CAPTURED", NOW - timedelta(hours=2)),
        make_record("TOOL_CAPTURED", NOW - timedelta(hours=1)),
        make_record("TOOL_CAPTURED", NOW - timedelta(minutes=30)),
        make_record(
            "DEDUP_DECISION", NOW - timedelta(hours=3),
            action="ACTION_REUSE_INC", level=1,
        ),
        make_record(
            "DEDUP_DECISION", NOW - timedelta(hours=2),
            action="ACTION_UPGRADE_MINOR", level=2,
        ),
        make_record(
            "DEDUP_DECISION", NOW - timedelta(hours=1),
            action="ACTION_CREATE_NEW", level=3,
        ),
        make_record("TOOL_ASSET_CREATED", NOW - timedelta(minutes=30)),
    ]
    invocations = [
        make_invocation(success=True, tokens_saved=100),
        make_invocation(success=True, tokens_saved=50),
        make_invocation(success=False, tokens_saved=30),
    ]
    engine = MetricsEngine(DashboardConfig(tokens_per_fresh_tool=2000), now_fn=lambda: NOW)
    overview = engine.overview(assets, records, invocations)
    kpis = overview.kpis
    assert kpis.cumulative_assets == 2
    # Reuse rate numerator and denominator both come from the ROI invocation plane.
    assert kpis.total_tool_calls == 3
    assert kpis.reuse_success_calls == 2
    assert kpis.reuse_rate == pytest.approx(2 / 3)
    assert kpis.tokens_saved == 180
    assert kpis.work_hours_saved == pytest.approx(0.09)
    # CREATE_NEW is not an intercept; the other two are, per level.
    assert kpis.dedup_intercepts == 2
    assert kpis.dedup_by_level == {"1": 1, "2": 1}
    status_map = {item.status: item.count for item in kpis.status_distribution}
    assert status_map[ToolStatus.VERIFIED.value] == 1
    assert status_map[ToolStatus.DRAFT.value] == 1
    assert overview.domain_distribution[0].key == "data_processing"
    assert overview.namespaces == ["ns_a"]


def test_overview_trend_buckets_hourly_and_daily():
    """7d windows bucket hourly; 30d windows bucket daily."""
    records = [
        make_record("TOOL_ASSET_CREATED", NOW - timedelta(hours=5)),
        make_record("TOOL_ASSET_CREATED", NOW - timedelta(hours=5)),
        make_record("DEDUP_DECISION", NOW - timedelta(hours=5), action="ACTION_REUSE_INC"),
        make_record("DEDUP_DECISION", NOW - timedelta(hours=29), action="ACTION_REUSE_INC"),
    ]
    invocations = [
        make_invocation(timestamp=NOW - timedelta(hours=5)),
        make_invocation(timestamp=NOW - timedelta(hours=29)),
    ]
    engine = MetricsEngine(now_fn=lambda: NOW)
    hourly = engine.overview([], records, invocations, range_spec="7d")
    assert hourly.granularity == "hour"
    bucket_5 = [p for p in hourly.trends if p.bucket == (NOW - timedelta(hours=5)).strftime("%Y-%m-%dT%H:00")]
    assert bucket_5 and bucket_5[0].new_generations == 2 and bucket_5[0].reuse_events == 1

    daily = engine.overview([], records, invocations, range_spec="30d")
    assert daily.granularity == "day"
    day_29 = [p for p in daily.trends if p.bucket == (NOW - timedelta(hours=29)).strftime("%Y-%m-%d")]
    assert day_29 and day_29[0].reuse_events == 1


def test_overview_namespace_filter():
    """The namespace narrowing scopes assets, records and invocations."""
    assets = [
        make_asset("ast_x", "a", namespace="ns_a"),
        make_asset("ast_y", "b", namespace="ns_b"),
    ]
    inside = NOW - timedelta(minutes=5)
    records = [
        make_record("TOOL_CAPTURED", inside, namespace="ns_a"),
        make_record("TOOL_CAPTURED", inside, namespace="ns_b"),
    ]
    invocations = [make_invocation(namespace="ns_a"), make_invocation(namespace="ns_b")]
    engine = MetricsEngine(now_fn=lambda: NOW)
    overview = engine.overview(assets, records, invocations, namespace="ns_b")
    assert overview.kpis.cumulative_assets == 1
    assert overview.kpis.total_tool_calls == 1
    assert overview.kpis.reuse_success_calls == 1


def test_overview_session_filter_keeps_asset_inventory_and_scopes_activity():
    """Session narrowing keeps the cross-session asset inventory and scopes activity."""
    assets = [
        make_asset("ast_x", "x", namespace="ns_a"),
        make_asset("ast_y", "y", namespace="ns_a"),
    ]
    records = [
        make_record(
            "TOOL_ASSET_CREATED", NOW - timedelta(hours=4), tool_id="ast_x",
            session_id="sess-1", extra_detail={"version": "1.0.0"},
        ),
        make_record(
            "TOOL_ASSET_CREATED", NOW - timedelta(hours=3), tool_id="ast_y",
            session_id="sess-2", extra_detail={"version": "1.0.0"},
        ),
        make_record("TOOL_REUSED", NOW - timedelta(hours=2), tool_id="ast_x", session_id="sess-1"),
        make_record(
            "TOOL_REUSED", NOW - timedelta(hours=1, minutes=50), tool_id="ast_y", session_id="sess-2",
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED", NOW - timedelta(hours=1, minutes=40),
            tool_id=None, namespace=None, session_id="sess-1",
        ),
        make_record(
            "DEDUP_DECISION", NOW - timedelta(hours=1, minutes=30), tool_id="ast_y",
            action="ACTION_REUSE_INC", level=1, session_id="sess-2",
        ),
        make_record("TOOL_REUSED", NOW - timedelta(hours=1, minutes=20), tool_id="ast_x"),
    ]
    invocations = [
        make_invocation(tool_id="ast_x", session_id="sess-1", tokens_saved=100),
        make_invocation(tool_id="ast_y", session_id="sess-2", tokens_saved=200),
        make_invocation(tool_id="ast_x", session_id="sess-2", success=False, tokens_saved=0),
        make_invocation(tool_id="ast_x", tokens_saved=50),
    ]
    engine = MetricsEngine(DashboardConfig(tokens_per_fresh_tool=2000), now_fn=lambda: NOW)
    overview = engine.overview(assets, records, invocations, session_id="sess-1")
    kpis = overview.kpis
    assert kpis.cumulative_assets == 2
    assert sum(item.count for item in kpis.status_distribution) == 2
    assert sum(item.count for item in overview.domain_distribution) == 2
    assert sum(item.count for item in overview.protocol_distribution) == 2
    assert kpis.total_tool_calls == 1
    assert kpis.reuse_success_calls == 1
    assert kpis.reuse_rate == pytest.approx(1.0)
    assert kpis.tokens_saved == 100
    assert kpis.retrieval_hits == 1
    assert kpis.capture_filtered == 1
    assert kpis.dedup_intercepts == 0
    assert overview.namespaces == ["ns_a"]
    assert [row.tool_id for row in engine.leaderboard(assets, invocations, session_id="sess-1")] == ["ast_x"]

    unfiltered = engine.overview(assets, records, invocations)
    assert unfiltered.kpis.cumulative_assets == 2
    assert unfiltered.kpis.total_tool_calls == 4
    assert unfiltered.kpis.retrieval_hits == 3


def test_leaderboard_session_filter_keeps_cross_session_asset_metadata():
    """A current-session ranking row resolves metadata for a previously created asset."""
    assets = [
        make_asset(
            "ast_x",
            "csv-export",
            version="2.0.0",
            status=ToolStatus.DRAFT,
            invoke_count=7,
        )
    ]
    invocations = [
        make_invocation(tool_id="ast_x", session_id="sess-1", tokens_saved=100),
        make_invocation(tool_id="ast_x", session_id="sess-2", tokens_saved=200),
    ]
    engine = MetricsEngine(
        DashboardConfig(tokens_per_fresh_tool=2000), now_fn=lambda: NOW
    )
    rows = engine.leaderboard(assets, invocations, session_id="sess-1")
    assert len(rows) == 1
    row = rows[0]
    assert row.tool_id == "ast_x"
    assert row.name == "csv-export"
    assert row.namespace == "ns_a"
    assert row.version == "2.0.0"
    assert row.status == ToolStatus.DRAFT.value
    assert row.reuse_count == 1
    assert row.tokens_saved == 100
    assert row.invoke_count == 7


def test_resolve_window_validation():
    """Custom ranges need bounds; unknown specs fail loud."""
    engine = MetricsEngine(now_fn=lambda: NOW)
    with pytest.raises(ValueError):
        engine.resolve_window("custom")
    with pytest.raises(ValueError):
        engine.resolve_window("99d")
    start, end, granularity = engine.resolve_window(
        "custom", start=NOW - timedelta(days=1), end=NOW
    )
    assert granularity == "hour"


# ---------------------------------------------------------------------------
# Engine — leaderboard + lineage
# ---------------------------------------------------------------------------


def test_leaderboard_sorting_and_limit():
    """Rows sort by the requested key and cap at the limit."""
    assets = [
        make_asset("ast_x", "x", invoke_count=10),
        make_asset("ast_y", "y", invoke_count=5),
        make_asset("ast_z", "z", invoke_count=1),
    ]
    invocations = [
        # ast_x: 3 reuses, all successful, 300 tokens.
        make_invocation(tool_id="ast_x", success=True, tokens_saved=100),
        make_invocation(tool_id="ast_x", success=True, tokens_saved=100),
        make_invocation(tool_id="ast_x", success=True, tokens_saved=100),
        # ast_y: 2 reuses, one successful, 100 tokens.
        make_invocation(tool_id="ast_y", success=True, tokens_saved=50),
        make_invocation(tool_id="ast_y", success=False, tokens_saved=50),
        # ast_z: 1 reuse, failed, 500 tokens.
        make_invocation(tool_id="ast_z", success=False, tokens_saved=500),
    ]
    engine = MetricsEngine(now_fn=lambda: NOW)
    by_reuse = engine.leaderboard(assets, invocations, sort_by="reuse_count")
    assert [r.tool_id for r in by_reuse] == ["ast_x", "ast_y", "ast_z"]
    assert by_reuse[0].reuse_count == 3
    assert by_reuse[0].success_rate == pytest.approx(1.0)

    by_tokens = engine.leaderboard(assets, invocations, sort_by="tokens_saved")
    assert by_tokens[0].tool_id == "ast_z"

    by_success = engine.leaderboard(assets, invocations, sort_by="success_rate")
    assert [r.tool_id for r in by_success] == ["ast_x", "ast_y", "ast_z"]

    limited = engine.leaderboard(assets, invocations, limit=2)
    assert len(limited) == 2

    with pytest.raises(ValueError):
        engine.leaderboard(assets, invocations, sort_by="nope")


def test_lineage_tree_and_smoke():
    """Version chain, edges, contracts and smoke report render into a tree."""
    root = make_asset("ast_v1", "tool", version="1.0.0")
    mid = make_asset("ast_v2", "tool", version="1.1.0", parent_version="1.0.0")
    tip = make_asset("ast_v3", "tool", version="2.0.0", parent_version="1.1.0",
                     status=ToolStatus.RECOMMENDED)
    sibling_ns = make_asset("ast_other", "tool", namespace="ns_b", version="9.0.0")
    smoke = {"ast_v3": SmokeTestResult(passed=True, status_after=ToolStatus.RECOMMENDED)}
    engine = MetricsEngine(now_fn=lambda: NOW)
    lineage = engine.lineage([root, mid, tip, sibling_ns], "ast_v2", smoke_reports=smoke)
    assert lineage is not None
    assert [n.version for n in lineage.nodes] == ["1.0.0", "1.1.0", "2.0.0"]
    assert {(e.parent, e.child) for e in lineage.edges} == {
        (None, "1.0.0"), ("1.0.0", "1.1.0"), ("1.1.0", "2.0.0"),
    }
    assert lineage.nodes[2].smoke_report is not None
    assert lineage.nodes[2].smoke_report.passed is True
    assert lineage.nodes[0].smoke_report is None
    assert engine.lineage([root], "ast_missing") is None


def test_review_rows_extract_diff_payload():
    """old_code/new_code are extracted from both key conventions."""
    engine = MetricsEngine(now_fn=lambda: NOW)
    event = make_review(detail={"old_code": "old()", "new_code": "new()"})
    rows = engine.review_rows([event], can_review=True)
    assert rows[0].old_code == "old()" and rows[0].new_code == "new()"
    alt = make_review("rev_2", detail={"existing_code": "e()", "candidate_code": "c()"})
    rows2 = engine.review_rows([alt])
    assert rows2[0].old_code == "e()" and rows2[0].new_code == "c()"
    assert rows2[0].can_review is False


# ---------------------------------------------------------------------------
# API — RBAC isolation
# ---------------------------------------------------------------------------


def test_api_member_scope_isolates_namespaces():
    """A Member never sees statistics of namespaces they are not in."""
    assets = [
        make_asset("ast_a", "tool_a", namespace="ns_a"),
        # ast_b belongs to someone else in a namespace member-a is not in.
        make_asset("ast_b", "tool_b", namespace="ns_b", owner_id="other-user"),
    ]
    inside = NOW - timedelta(minutes=5)
    records = [
        make_record("TOOL_CAPTURED", inside, tool_id="ast_a", namespace="ns_a"),
        make_record(
            "TOOL_CAPTURED", inside, tool_id="ast_b", namespace="ns_b",
            user_id="other-user",
        ),
    ]
    invocations = [
        make_invocation(tool_id="ast_a", namespace="ns_a"),
        make_invocation(tool_id="ast_b", namespace="ns_b"),
    ]
    reviews = [
        make_review("rev_a", namespace="ns_a", tool_id="ast_a"),
        make_review("rev_b", namespace="ns_b", tool_id="ast_b"),
    ]
    api = make_api(assets, records, invocations, reviews, role_users=MAINTAINERS + MEMBERS)

    member_overview = api.handle("GET", "/api/v1/dashboard/overview", {"actor": "member-a"})
    assert member_overview.status == 200
    body = member_overview.body
    assert body["kpis"]["cumulative_assets"] == 1
    assert body["kpis"]["total_tool_calls"] == 1

    member_board = api.handle("GET", "/api/v1/dashboard/leaderboard", {"actor": "member-a"})
    assert [r["tool_id"] for r in member_board.body["rows"]] == ["ast_a"]

    member_reviews = api.handle("GET", "/api/v1/dashboard/reviews", {"actor": "member-a"})
    assert [r["event_id"] for r in member_reviews.body["rows"]] == ["rev_a"]

    maintainer_overview = api.handle(
        "GET", "/api/v1/dashboard/overview", {"actor": "maint-1"}
    )
    assert maintainer_overview.body["kpis"]["cumulative_assets"] == 2
    assert maintainer_overview.body["kpis"]["total_tool_calls"] == 2


def test_api_session_query_scopes_activity_and_keeps_asset_inventory():
    """The session_id query parameter narrows activity while assets stay cumulative."""
    assets = [
        make_asset("ast_a", "tool_a", namespace="ns_a"),
        make_asset("ast_b", "tool_b", namespace="ns_a"),
    ]
    records = [
        make_record(
            "TOOL_ASSET_CREATED", NOW - timedelta(hours=4), tool_id="ast_a",
            session_id="sess-1", extra_detail={"version": "1.0.0"},
        ),
        make_record(
            "TOOL_ASSET_CREATED", NOW - timedelta(hours=3), tool_id="ast_b",
            session_id="sess-2", extra_detail={"version": "1.0.0"},
        ),
        make_record(
            "TOOL_REUSED", NOW - timedelta(hours=2), tool_id="ast_a",
            namespace="ns_a", session_id="sess-1", extra_detail={"stage": "search"},
        ),
        make_record(
            "TOOL_REUSED", NOW - timedelta(hours=1), tool_id="ast_b",
            namespace="ns_a", session_id="sess-2", extra_detail={"stage": "search"},
        ),
    ]
    invocations = [
        make_invocation(tool_id="ast_a", namespace="ns_a", session_id="sess-1"),
        make_invocation(tool_id="ast_b", namespace="ns_a", session_id="sess-2"),
    ]
    api = make_api(assets, records, invocations, role_users=MAINTAINERS)

    overview = api.handle(
        "GET", "/api/v1/dashboard/overview", {"actor": "maint-1", "session_id": "sess-1"}
    )
    assert overview.status == 200
    assert overview.body["kpis"]["cumulative_assets"] == 2
    assert sum(item["count"] for item in overview.body["kpis"]["status_distribution"]) == 2
    assert overview.body["kpis"]["total_tool_calls"] == 1
    assert overview.body["kpis"]["retrieval_hits"] == 1

    leaderboard = api.handle(
        "GET", "/api/v1/dashboard/leaderboard", {"actor": "maint-1", "session_id": "sess-1"}
    )
    assert [row["tool_id"] for row in leaderboard.body["rows"]] == ["ast_a"]

    activity = api.handle(
        "GET", "/api/v1/dashboard/activity-stream", {"actor": "maint-1", "session_id": "sess-1"}
    )
    assert activity.status == 200
    assert len(activity.body["items"]) == 2
    assert {item["tool_id"] for item in activity.body["items"]} == {"ast_a"}

    unfiltered = api.handle(
        "GET", "/api/v1/dashboard/overview", {"actor": "maint-1"}
    )
    assert unfiltered.body["kpis"]["cumulative_assets"] == 2
    assert unfiltered.body["kpis"]["retrieval_hits"] == 2

    invalid = api.handle(
        "GET", "/api/v1/dashboard/overview", {"actor": "maint-1", "session_id": "   "}
    )
    assert invalid.status == 400


def test_api_overview_and_leaderboard_fallback_to_audit_reuse_without_invocations():
    """Audit-only live traffic: reuse KPIs/trend/leaderboard mirror the activity stream."""
    assets = [make_asset("ast_a", "tool_a", namespace="ns_a")]
    records = [
        make_record(
            "TOOL_REUSED", NOW - timedelta(hours=1), tool_id="ast_a",
            namespace="ns_a", session_id="sess-1", extra_detail={"stage": "search"},
        ),
        make_record(
            "TOOL_REUSED", NOW - timedelta(minutes=50), tool_id="ast_a",
            namespace="ns_a", session_id="sess-1", extra_detail={"stage": "search"},
        ),
        make_record(
            "DEDUP_DECISION", NOW - timedelta(minutes=40), tool_id="ast_a",
            namespace="ns_a", action="ACTION_REUSE_INC", level=1, session_id="sess-1",
        ),
        make_record(
            "TOOL_REUSED", NOW - timedelta(days=10), tool_id="ast_a",
            namespace="ns_a", session_id="sess-1",
        ),
        make_record(
            "TOOL_REUSED", NOW - timedelta(minutes=30), tool_id="ast_a",
            namespace="ns_a", session_id="sess-2",
        ),
    ]
    api = make_api(assets, records, role_users=MAINTAINERS)

    overview = api.handle(
        "GET", "/api/v1/dashboard/overview", {"actor": "maint-1", "session_id": "sess-1"}
    )
    assert overview.status == 200
    kpis = overview.body["kpis"]
    assert kpis["total_tool_calls"] == 3
    assert kpis["reuse_success_calls"] == 3
    assert kpis["reuse_rate"] == pytest.approx(1.0)
    assert kpis["tokens_saved"] == 6000
    assert kpis["work_hours_saved"] == pytest.approx(3.0)
    assert kpis["retrieval_hits"] == 2
    assert kpis["dedup_intercepts"] == 1
    assert sum(point["reuse_events"] for point in overview.body["trends"]) == 3

    leaderboard = api.handle(
        "GET", "/api/v1/dashboard/leaderboard", {"actor": "maint-1", "session_id": "sess-1"}
    )
    assert [row["tool_id"] for row in leaderboard.body["rows"]] == ["ast_a"]
    assert leaderboard.body["rows"][0]["reuse_count"] == 3
    assert leaderboard.body["rows"][0]["tokens_saved"] == 6000
    assert leaderboard.body["rows"][0]["success_rate"] == pytest.approx(1.0)


def test_api_unknown_actor_denied_and_missing_actor_401():
    """Unknown actors get nothing (fail closed); missing actor is 401."""
    api = make_api([make_asset("ast_a", "a")], role_users=MAINTAINERS)
    unknown = api.handle("GET", "/api/v1/dashboard/overview", {"actor": "ghost"})
    assert unknown.status == 403
    assert unknown.body["error_code"] == "ERR_RBX_USER_UNKNOWN"
    anonymous = api.handle("GET", "/api/v1/dashboard/overview", {})
    assert anonymous.status == 401
    assert anonymous.body["error_code"] == "ERR_DASHBOARD_NO_ACTOR"


def test_api_member_audit_records_scoped():
    """Members only retrieve audit records of their own scope."""
    records = [
        make_record("TOOL_CAPTURED", NOW, tool_id="ast_a", namespace="ns_a", user_id="member-a"),
        make_record("TOOL_CAPTURED", NOW, tool_id="ast_b", namespace="ns_b", user_id="other"),
        make_record("TOOL_CAPTURED", NOW, tool_id="ast_a", namespace="ns_a", user_id="member-a", task_id="task-9"),
    ]
    api = make_api([], records, role_users=MAINTAINERS + MEMBERS)
    member_search = api.handle(
        "GET", "/api/v1/dashboard/audit/search", {"actor": "member-a"}
    )
    assert len(member_search.body["rows"]) == 2
    maintainer_search = api.handle(
        "GET", "/api/v1/dashboard/audit/search", {"actor": "maint-1"}
    )
    assert len(maintainer_search.body["rows"]) == 3
    by_task = api.handle(
        "GET", "/api/v1/dashboard/audit/search",
        {"actor": "maint-1", "task_id": "task-9"},
    )
    assert len(by_task.body["rows"]) == 1


# ---------------------------------------------------------------------------
# API — TTL cache
# ---------------------------------------------------------------------------


def test_api_ttl_cache_hits_and_expiry():
    """Hot GET routes serve from cache within TTL and recompute after."""
    clock = FrozenClock()
    engine = CountingEngine(DashboardConfig(cache_ttl_sec=60), now_fn=clock)
    api = make_api(
        [make_asset("ast_a", "a")], role_users=MAINTAINERS, engine=engine, clock=clock
    )
    query = {"actor": "maint-1"}
    first = api.handle("GET", "/api/v1/dashboard/overview", query)
    second = api.handle("GET", "/api/v1/dashboard/overview", query)
    assert first.status == 200 and second.status == 200
    assert engine.overview_calls == 1  # second call served from cache

    clock.advance(seconds=61)
    third = api.handle("GET", "/api/v1/dashboard/overview", query)
    assert engine.overview_calls == 2  # TTL expired → recompute

    api.invalidate()
    api.handle("GET", "/api/v1/dashboard/overview", query)
    assert engine.overview_calls == 3  # explicit invalidation


def test_api_cache_keyed_per_actor_and_params():
    """Different actors or filters never share a cache entry."""
    engine = CountingEngine(DashboardConfig(cache_ttl_sec=60), now_fn=lambda: NOW)
    api = make_api(
        [make_asset("ast_a", "a", namespace="ns_a"), make_asset("ast_b", "b", namespace="ns_b")],
        role_users=MAINTAINERS + MEMBERS,
        engine=engine,
    )
    api.handle("GET", "/api/v1/dashboard/overview", {"actor": "maint-1"})
    api.handle("GET", "/api/v1/dashboard/overview", {"actor": "member-a"})
    api.handle("GET", "/api/v1/dashboard/overview", {"actor": "maint-1", "namespace": "ns_b"})
    assert engine.overview_calls == 3


# ---------------------------------------------------------------------------
# API — CSV export + XSS escaping
# ---------------------------------------------------------------------------


def test_escape_csv_cell_neutralizes_formula_and_html():
    """Formula prefixes get a quote guard; HTML entities are escaped."""
    assert escape_csv_cell("=CMD|calc") == "'=CMD|calc"
    assert escape_csv_cell("+1") == "'+1"
    assert escape_csv_cell("-2") == "'-2"
    assert escape_csv_cell("@x") == "'@x"
    assert escape_csv_cell("plain") == "plain"
    assert escape_csv_cell("<script>") == "&lt;script&gt;"
    assert escape_csv_cell('a"b') == "a&quot;b"
    assert escape_csv_cell(None) == ""


def test_csv_export_escapes_user_controlled_cells():
    """Domain/protocol keys from asset data are escaped in the CSV report."""
    assets = [make_asset("ast_x", "x", domain="=CMD|evil")]
    engine = MetricsEngine(now_fn=lambda: NOW)
    overview = engine.overview(assets, [], [])
    csv_text = render_csv(overview)
    assert "'=CMD|evil" in csv_text
    assert "=CMD|evil" not in csv_text.replace("'=CMD|evil", "")


def test_api_csv_route_content_type():
    """The export route returns text/csv with the escaped report."""
    api = make_api([make_asset("ast_a", "a")], role_users=MAINTAINERS)
    response = api.handle(
        "GET", "/api/v1/dashboard/overview/export.csv", {"actor": "maint-1"}
    )
    assert response.status == 200
    assert response.content_type.startswith("text/csv")
    assert "cumulative_assets" in response.body


# ---------------------------------------------------------------------------
# Frontend XSS-safety rule (no HTML sinks in app.js)
# ---------------------------------------------------------------------------


def test_app_js_has_no_html_sinks():
    """The SPA source must not contain any HTML-injection sink.

    All user-generated strings are rendered via textContent/createTextNode;
    a sink here would re-open the XSS hole the AC closes.
    """
    source = Path(__file__).resolve().parents[1] / "dashboard" / "static" / "app.js"
    text = source.read_text(encoding="utf-8")
    # Strip comments so the safety-rule documentation does not self-match.
    stripped = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    stripped = re.sub(r"^\s*//.*$", "", stripped, flags=re.MULTILINE)
    banned = [
        r"\.innerHTML\s*=",
        r"\.outerHTML\s*=",
        r"\.insertAdjacentHTML\s*\(",
        r"document\.write",
        r"(^|[^.\w])eval\s*\(",
        r"new\s+Function\s*\(",
    ]
    for pattern in banned:
        assert not re.search(pattern, stripped), f"banned sink {pattern!r} in app.js"


# ---------------------------------------------------------------------------
# API — review callbacks (T7.4) + conflict handling
# ---------------------------------------------------------------------------


def make_workbench_api(tmp_path, role_users=None):
    """Workbench + API wired over one in-memory review store."""
    users = role_users or (MAINTAINERS + MEMBERS)
    rbac = RoleBasedAccessControl()
    for user_id, role, namespaces in users:
        rbac.register_user(user_id, role, namespaces)
    store = InMemoryReviewStore()
    workbench = ReviewWorkbench(rbac=rbac, store=store)
    event = workbench.publish(
        ReviewEventType.MERGE_CANDIDATE_CONFIRM,
        reviewer_id="maint-1",
        tool_id="ast_x",
        namespace="ns_a",
        detail={"old_code": "old()", "new_code": "new()"},
    )
    api = make_api(
        [make_asset("ast_x", "x")],
        reviews=store.list_review_events(),
        role_users=users,
        workbench=workbench,
    )
    return api, workbench, store, event


def test_review_callback_maintainer_applies_and_audits(tmp_path):
    """A Maintainer confirm-merge applies, audits, and resolves the todo."""
    sink = RingBufferSink(tmp_path / "audit.db", capacity=100)
    writer = AuditWriter(sink, batch_size=10)
    rbac = RoleBasedAccessControl()
    rbac.register_user("maint-1", UserRole.MAINTAINER, {"ns_a"})
    store = InMemoryReviewStore()
    workbench = ReviewWorkbench(store, rbac)
    event = workbench.publish(
        ReviewEventType.MERGE_CANDIDATE_CONFIRM,
        reviewer_id="maint-1",
        tool_id="ast_x",
        namespace="ns_a",
    )
    api = make_api(
        [make_asset("ast_x", "x")],
        reviews=store.list_review_events(),
        role_users=[("maint-1", UserRole.MAINTAINER, {"ns_a"})],
        workbench=workbench,
        audit_writer=writer,
    )
    response = api.handle(
        "POST",
        f"/api/v1/dashboard/reviews/{event.event_id}/callback",
        {},
        {"actor": "maint-1", "action": ReviewAction.CONFIRM_MERGE.value},
    )
    assert response.status == 200
    assert response.body == {"applied": True, "new_status": "confirmed"}
    assert store.get_review_event(event.event_id).status == "confirmed"
    written = writer.written_records()
    assert any(r["event_type"] == "REVIEW_CALLBACK_APPLIED" for r in written)
    assert writer.verify_chain_integrity() is True


def test_review_callback_member_denied_and_conflict_409():
    """Members are denied; a second actor on a resolved todo gets 409."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("maint-1", UserRole.MAINTAINER, {"ns_a"})
    rbac.register_user("member-a", UserRole.MEMBER, {"ns_a"})
    store = InMemoryReviewStore()
    workbench = ReviewWorkbench(store, rbac)
    event = workbench.publish(
        ReviewEventType.REDACT_REVERT_REQUEST,
        reviewer_id="maint-1",
        tool_id="ast_x",
        namespace="ns_a",
    )
    api = make_api(
        [make_asset("ast_x", "x")],
        reviews=store.list_review_events(),
        role_users=[("maint-1", UserRole.MAINTAINER, {"ns_a"}),
                    ("member-a", UserRole.MEMBER, {"ns_a"})],
        workbench=workbench,
    )
    denied = api.handle(
        "POST",
        f"/api/v1/dashboard/reviews/{event.event_id}/callback",
        {},
        {"actor": "member-a", "action": ReviewAction.APPROVE_REVERT.value},
    )
    assert denied.status == 403
    assert denied.body["error_code"] == "ERR_RBX_DENIED"

    applied = api.handle(
        "POST",
        f"/api/v1/dashboard/reviews/{event.event_id}/callback",
        {},
        {"actor": "maint-1", "action": ReviewAction.APPROVE_REVERT.value},
    )
    assert applied.status == 200

    conflict = api.handle(
        "POST",
        f"/api/v1/dashboard/reviews/{event.event_id}/callback",
        {},
        {"actor": "maint-1", "action": ReviewAction.DENY_REVERT.value},
    )
    assert conflict.status == 409
    assert conflict.body["error_code"] == "ERR_REVIEW_CONFLICT"
    assert "已被其他管理员处理" in conflict.body["message"]


def test_review_callback_unknown_action_400():
    """Unknown callback actions fail loud with a registered code."""
    api, _, _, event = make_workbench_api(Path("."))
    response = api.handle(
        "POST",
        f"/api/v1/dashboard/reviews/{event.event_id}/callback",
        {},
        {"actor": "maint-1", "action": "TELEPORT"},
    )
    assert response.status == 400
    assert response.body["error_code"] == "ERR_CALLER_INPUT_INVALID_ARG"


# ---------------------------------------------------------------------------
# API — asset status transitions (T7.3 maintainer buttons)
# ---------------------------------------------------------------------------


class RecordingSource(StaticDataSource):
    """Static source that records upserts (persistence proof)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.upserted: list[ToolAsset] = []

    def upsert_asset(self, asset: ToolAsset) -> None:
        self.upserted.append(asset)

    def get_assets(self) -> list[ToolAsset]:
        # Serve the live (post-upsert) state so re-reads see the change.
        if self.upserted:
            return list(self.upserted)
        return super().get_assets()


def test_asset_status_promote_requires_maintainer_and_audits(tmp_path):
    """Maintainer promotes Verified→Recommended; member is denied; audited."""
    writer = AuditWriter(RingBufferSink(tmp_path / "audit.db", capacity=100), batch_size=10)
    asset = make_asset("ast_x", "x", status=ToolStatus.VERIFIED)
    source = RecordingSource(assets=[asset])
    rbac = RoleBasedAccessControl()
    rbac.register_user("maint-1", UserRole.MAINTAINER, {"ns_a"})
    rbac.register_user("member-a", UserRole.MEMBER, {"ns_a"})
    api = DashboardApi(source, rbac, audit_writer=writer, now_fn=lambda: NOW)

    denied = api.handle(
        "POST", "/api/v1/dashboard/assets/ast_x/status", {},
        {"actor": "member-a", "status": "Recommended"},
    )
    assert denied.status == 403

    ok = api.handle(
        "POST", "/api/v1/dashboard/assets/ast_x/status", {},
        {"actor": "maint-1", "status": "Recommended"},
    )
    assert ok.status == 200
    assert ok.body == {"tool_id": "ast_x", "status": "Recommended"}
    assert source.upserted and source.upserted[0].status is ToolStatus.RECOMMENDED
    assert any(
        r["event_type"] == "TOOL_STATUS_CHANGED" for r in writer.written_records()
    )
    assert writer.verify_chain_integrity() is True

    lineage = api.handle(
        "GET", "/api/v1/dashboard/assets/ast_x/lineage", {"actor": "maint-1"}
    )
    assert lineage.body["can_govern"] is True


def test_asset_status_invalid_transition_and_unknown_status():
    """Draft→Recommended is rejected; unknown status names fail loud."""
    asset = make_asset("ast_x", "x", status=ToolStatus.DRAFT)
    api = make_api([asset], role_users=MAINTAINERS)
    bad_transition = api.handle(
        "POST", "/api/v1/dashboard/assets/ast_x/status", {},
        {"actor": "maint-1", "status": "Recommended"},
    )
    assert bad_transition.status == 409
    assert bad_transition.body["error_code"] == "ERR_ASSET_STATUS_TRANSITION"

    unknown = api.handle(
        "POST", "/api/v1/dashboard/assets/ast_x/status", {},
        {"actor": "maint-1", "status": "Promoted"},
    )
    assert unknown.status == 400

    missing = api.handle(
        "POST", "/api/v1/dashboard/assets/ast_ghost/status", {},
        {"actor": "maint-1", "status": "Recommended"},
    )
    assert missing.status == 404


def test_member_lineage_hides_govern_buttons():
    """can_govern is False for Members even on visible assets."""
    asset = make_asset("ast_x", "x", status=ToolStatus.VERIFIED, owner_id="member-a")
    api = make_api([asset], role_users=MEMBERS)
    lineage = api.handle(
        "GET", "/api/v1/dashboard/assets/ast_x/lineage", {"actor": "member-a"}
    )
    assert lineage.status == 200
    assert lineage.body["can_govern"] is False


# ---------------------------------------------------------------------------
# API — audit hash-chain verification (T7.4 button backend)
# ---------------------------------------------------------------------------


def test_audit_verify_intact_and_tampered(tmp_path):
    """Intact chain verifies; a mutated record is caught with its index."""
    writer = AuditWriter(RingBufferSink(tmp_path / "audit.db", capacity=100), batch_size=5)
    actor = {"user_id": "maint-1"}
    from core.models import AuditActor, AuditTarget

    for i in range(6):
        writer.append(
            "TOOL_CAPTURED",
            AuditActor(user_id="maint-1", role=UserRole.MAINTAINER),
            AuditTarget(tool_id="ast_x", namespace="ns_a"),
            {"index": i},
        )
    writer.flush(force=True)
    records = writer.written_records()

    api = make_api([], records, role_users=MAINTAINERS)
    intact = api.handle("GET", "/api/v1/dashboard/audit/verify", {"actor": "maint-1"})
    assert intact.body == {"intact": True, "record_count": 6, "divergent_index": None}

    tampered = [dict(r) for r in records]
    tampered[3]["sanitized_detail"] = {"index": 999}
    api2 = make_api([], tampered, role_users=MAINTAINERS)
    broken = api2.handle("GET", "/api/v1/dashboard/audit/verify", {"actor": "maint-1"})
    assert broken.body["intact"] is False
    assert broken.body["divergent_index"] == 3


# ---------------------------------------------------------------------------
# Performance budget (T7.1: 100k records, cold < 10 s, cached < 300 ms)
# ---------------------------------------------------------------------------


def test_100k_record_performance_budget():
    """Cold aggregation over 100k audit records stays < 10 s; cached < 300 ms."""
    base = NOW - timedelta(days=29)
    event_types = ["TOOL_CAPTURED", "DEDUP_DECISION", "TOOL_ASSET_CREATED"]
    records = []
    for i in range(100_000):
        event_type = event_types[i % 3]
        detail = {"stage": event_type}
        if event_type == "DEDUP_DECISION":
            detail["action"] = (
                "ACTION_REUSE_INC" if i % 2 else "ACTION_CREATE_NEW"
            )
            detail["level"] = 1 + (i % 3)
        records.append(
            {
                "audit_id": f"aud_{i:08d}",
                "prev_record_hash": "0" * 64,
                "record_hash": "0" * 64,
                "timestamp": (base + timedelta(seconds=i * 25)).isoformat(),
                "event_type": event_type,
                "actor": {"user_id": "maint-1", "role": "Maintainer", "task_id": f"t{i % 100}"},
                "target": {"tool_id": f"ast_{i % 500}", "version": "1.0.0", "namespace": "ns_a"},
                "sanitized_detail": detail,
            }
        )
    assets = [make_asset(f"ast_{i}", f"tool_{i}", invoke_count=i) for i in range(500)]
    invocations = [
        make_invocation(tool_id=f"ast_{i % 500}", tokens_saved=10 + (i % 7))
        for i in range(2_000)
    ]
    api = make_api(
        assets, records, invocations, role_users=MAINTAINERS,
        config=DashboardConfig(cache_ttl_sec=60),
    )
    query = {"actor": "maint-1", "range": "30d"}

    started = time.perf_counter()
    cold = api.handle("GET", "/api/v1/dashboard/overview", query)
    cold_seconds = time.perf_counter() - started
    assert cold.status == 200
    assert cold_seconds < 10.0, f"cold aggregation took {cold_seconds:.2f}s"

    # Cached responses: every one of 20 repeats must stay under 300 ms (P95 proxy).
    warm_times = []
    for _ in range(20):
        started = time.perf_counter()
        api.handle("GET", "/api/v1/dashboard/overview", query)
        warm_times.append(time.perf_counter() - started)
    assert max(warm_times) < 0.3, f"cached response took {max(warm_times) * 1000:.1f}ms"

    # Leaderboard and audit search also stay responsive on the hot path.
    started = time.perf_counter()
    board = api.handle("GET", "/api/v1/dashboard/leaderboard", query)
    assert board.status == 200 and time.perf_counter() - started < 10.0
    started = time.perf_counter()
    search = api.handle(
        "GET", "/api/v1/dashboard/audit/search",
        {"actor": "maint-1", "tool_id": "ast_42", "limit": "50"},
    )
    assert search.status == 200 and time.perf_counter() - started < 10.0


# ---------------------------------------------------------------------------
# Server adapter smoke (real socket, ephemeral port)
# ---------------------------------------------------------------------------


def test_server_serves_api_and_static(tmp_path):
    """The stdlib server routes API JSON and serves the SPA shell."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("demo", UserRole.MAINTAINER, {"ns_a"})
    api = make_api([make_asset("ast_x", "x")], role_users=[("demo", UserRole.MAINTAINER, {"ns_a"})])
    server = serve(api, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/v1/dashboard/overview?actor=demo", timeout=5
        ) as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("application/json")
            assert response.headers["Cache-Control"] == "no-store"
            payload = response.read().decode("utf-8")
            assert '"cumulative_assets": 1' in payload or '"cumulative_assets":1' in payload

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            html = response.read().decode("utf-8")
            assert "<title>" in html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/app.js", timeout=5) as response:
            assert response.headers["Content-Type"].startswith("text/javascript")

        # Path traversal falls back to the SPA shell, never leaks foreign files.
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/../../Windows/win.ini", timeout=5
        ) as response:
            assert response.status == 200
            assert "<title>" in response.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
