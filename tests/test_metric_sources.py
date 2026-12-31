"""Contracts for the separated retrieval, invocation, and interception sources."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from benchmarks.baseline_stubs import build_tool_asset
from bridge import dsh_bridge
from bridge.dsh_bridge import BridgeError
from core.models import (
    InvocationRecord,
    ToolAsset,
    ToolStatus,
    UserRole,
)
from dashboard.activity_stream import (
    BADGE_REUSE_SUCCESS,
    build_activity_stream,
)
from dashboard.api import DashboardApi, LiveDataSource, StaticDataSource
from dashboard.metrics import DashboardConfig, MetricsEngine
from governance.audit import SqliteAuditLog
from governance.invocation_store import SqliteInvocationStore
from governance.rbac import RoleBasedAccessControl
from registry.asset_store import SqliteAssetStore

NS_A = "team_demo/ns_a"
NS_B = "team_demo/ns_b"
NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)

TOOL_CODE = (
    "def normalize_phone_cn(phone: str) -> str:\n"
    "    '''Normalize a mainland China mobile phone number.'''\n"
    "    digits = ''.join(ch for ch in phone if ch.isdigit())\n"
    "    return digits[-11:]\n"
)
TOOL_CODE_B = (
    "def normalize_phone_us(phone: str) -> str:\n"
    "    '''Normalize a US phone number.'''\n"
    "    digits = ''.join(ch for ch in phone if ch.isdigit())\n"
    "    return digits[-10:]\n"
)


class _Stream:
    def __init__(self) -> None:
        self.parts: list[str] = []

    def write(self, text: str) -> int:
        self.parts.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    def reconfigure(self, **kwargs: object) -> None:
        return None

    @property
    def text(self) -> str:
        return "".join(self.parts)


def run_bridge(monkeypatch, data_dir: Path, *argv: str) -> dict:
    out = _Stream()
    err = _Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    rc = dsh_bridge.main(["--data-dir", str(data_dir), *argv])
    assert err.text == ""
    assert rc == 0
    return json.loads(out.text)


def read_audit_records(data_dir: Path) -> list[dict]:
    sink = SqliteAuditLog(data_dir / "audit_log.db")
    try:
        return list(sink.all_records())
    finally:
        sink.close()


def _mcp_config(dependencies: list[str]) -> str:
    return json.dumps(
        {
            "name": "weather_lookup",
            "description": "Query the weather service",
            "inputSchema": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
            },
            "outputSchema": {
                "type": "object",
                "properties": {"temp": {"type": "number"}},
            },
            "url": "https://api.example.com/weather",
            "method": "GET",
            "dependencies": dependencies,
        }
    )


def make_asset(
    tool_id: str,
    *,
    namespace: str = NS_A,
    name: str | None = None,
    created_at: datetime = NOW - timedelta(hours=1),
) -> ToolAsset:
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace=namespace,
        name=name or tool_id,
        version="1.0.0",
        summary="Contract fixture asset.",
        code="def demo():\n    return 1\n",
        domain="general",
    )
    return asset.model_copy(
        update={
            "status": ToolStatus.VERIFIED,
            "audit_meta": asset.audit_meta.model_copy(
                update={"created_at": created_at}
            ),
        }
    )


def make_record(
    event_type: str,
    timestamp: datetime,
    *,
    tool_id: str | None = "ast_a",
    namespace: str = NS_A,
    detail: dict | None = None,
) -> dict:
    return {
        "audit_id": f"aud_{event_type}_{timestamp.isoformat()}",
        "prev_record_hash": "0" * 64,
        "record_hash": "0" * 64,
        "timestamp": timestamp.isoformat(),
        "event_type": event_type,
        "actor": {"user_id": "member-a", "role": "Member", "task_id": "task-1"},
        "target": {"tool_id": tool_id, "version": "1.0.0", "namespace": namespace},
        "sanitized_detail": detail or {"stage": event_type},
    }


def test_bridge_emits_dedup_decision_for_create_reuse_and_upgrade(monkeypatch, tmp_path):
    first = run_bridge(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS_A,
        "--no-smoke",
    )
    assert first["decision"]["action"] == "ACTION_CREATE_NEW"
    records = read_audit_records(tmp_path)
    assert [r["event_type"] for r in records] == ["DEDUP_DECISION", "TOOL_ASSET_CREATED"]
    assert records[0]["sanitized_detail"]["action"] == "ACTION_CREATE_NEW"
    assert records[0]["sanitized_detail"]["version"] == "0.1.0"
    assert records[1]["sanitized_detail"]["version"] == "0.1.0"

    reused = run_bridge(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS_A,
        "--no-smoke",
    )
    assert reused["decision"]["action"] == "ACTION_REUSE_INC"
    records = read_audit_records(tmp_path)
    assert [r["event_type"] for r in records] == [
        "DEDUP_DECISION",
        "TOOL_ASSET_CREATED",
        "DEDUP_DECISION",
    ]
    assert records[-1]["sanitized_detail"]["action"] == "ACTION_REUSE_INC"

    upgrade_dir = tmp_path / "upgrade"
    upgrade_dir.mkdir()
    run_bridge(
        monkeypatch,
        upgrade_dir,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(["a"]),
        "--namespace",
        NS_A,
    )
    upgraded = run_bridge(
        monkeypatch,
        upgrade_dir,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(["a", "b"]),
        "--namespace",
        NS_A,
    )
    assert upgraded["decision"]["action"] == "ACTION_UPGRADE_MINOR"
    records = read_audit_records(upgrade_dir)
    assert [r["event_type"] for r in records] == [
        "DEDUP_DECISION",
        "TOOL_ASSET_CREATED",
        "DEDUP_DECISION",
        "TOOL_ASSET_CREATED",
    ]
    assert records[2]["sanitized_detail"]["action"] == "ACTION_UPGRADE_MINOR"
    assert records[2]["sanitized_detail"]["version"] == "0.1.1"
    assert records[3]["sanitized_detail"]["version"] == "0.1.1"


def test_audit_reuse_fallback_agrees_with_activity_stream_without_invocations():
    """When invocation rows are absent, reuse KPIs count the stream's reuse-success records."""
    assets = [make_asset("ast_a", name="export_csv", created_at=NOW - timedelta(days=30))]
    records = [
        make_record("TOOL_REUSED", NOW - timedelta(hours=2), detail={"stage": "search"}),
        make_record(
            "TOOL_REUSED",
            NOW - timedelta(hours=1),
            detail={"stage": "search", "saved_tokens_est": 500},
        ),
        make_record(
            "DEDUP_DECISION",
            NOW - timedelta(minutes=30),
            detail={"action": "ACTION_REUSE_INC", "level": 1},
        ),
        # Failed reuse mounts are blocked rows, not reuse success.
        make_record(
            "TOOL_LAZY_MOUNTED",
            NOW - timedelta(minutes=20),
            tool_id="ast_a",
            detail={"status": "FAILED", "error_code": "ERR_PARAM_MISSING"},
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED", NOW - timedelta(minutes=10), detail={"stage": "capture"}
        ),
    ]
    engine = MetricsEngine(DashboardConfig(tokens_per_fresh_tool=2000), now_fn=lambda: NOW)
    overview = engine.overview(assets, records, [])
    kpis = overview.kpis
    assert kpis.total_tool_calls == 3
    assert kpis.reuse_success_calls == 3
    assert kpis.reuse_rate == pytest.approx(1.0)
    assert kpis.tokens_saved == 4500  # 2000 + 500 + 2000
    assert kpis.work_hours_saved == pytest.approx(2.25)
    assert kpis.retrieval_hits == 2
    assert kpis.dedup_intercepts == 1
    assert kpis.capture_filtered == 1
    assert sum(point.reuse_events for point in overview.trends) == 3

    leaderboard = engine.leaderboard(assets, [], audit_records=records)
    assert len(leaderboard) == 1
    row = leaderboard[0]
    assert (row.tool_id, row.name, row.reuse_count) == ("ast_a", "export_csv", 3)
    assert row.success_rate == pytest.approx(1.0)
    assert row.tokens_saved == 4500

    page = build_activity_stream(records, assets)
    reuse_items = [item for item in page.items if item.badge_type == BADGE_REUSE_SUCCESS]
    assert len(reuse_items) == 3
    assert sum(item.saved_tokens_est for item in reuse_items) == 4500


def test_metrics_separate_retrieval_invocations_and_interceptions():
    assets = [
        make_asset("ast_a", created_at=NOW - timedelta(hours=2)),
        make_asset("ast_b", created_at=NOW - timedelta(hours=3)),
        make_asset("ast_old", created_at=NOW - timedelta(days=30)),
    ]
    records = [
        # ast_b has a creation event: its created_at fallback must not double count it.
        make_record(
            "TOOL_ASSET_CREATED",
            NOW - timedelta(hours=3),
            tool_id="ast_b",
            detail={"stage": "ingest", "action": "ACTION_CREATE_NEW", "version": "1.0.0"},
        ),
        make_record("TOOL_REUSED", NOW - timedelta(hours=1), detail={"stage": "search"}),
        make_record("TOOL_REUSED", NOW - timedelta(hours=1), detail={"stage": "search"}),
        make_record("TOOL_CAPTURE_REJECTED", NOW - timedelta(hours=1), detail={"stage": "capture"}),
        make_record("TOOL_CAPTURE_REJECTED", NOW - timedelta(hours=1), detail={"stage": "capture"}),
        make_record("TOOL_CAPTURE_REJECTED", NOW - timedelta(hours=1), detail={"stage": "capture"}),
        make_record(
            "DEDUP_DECISION",
            NOW - timedelta(hours=1),
            detail={"stage": "ingest", "action": "ACTION_REUSE_INC", "level": 1},
        ),
        make_record(
            "DEDUP_DECISION",
            NOW - timedelta(hours=1),
            detail={"stage": "ingest", "action": "ACTION_UPGRADE_MINOR", "level": 2},
        ),
        make_record(
            "DEDUP_DECISION",
            NOW - timedelta(hours=1),
            detail={"stage": "ingest", "action": "ACTION_CREATE_NEW", "level": 3},
        ),
    ]
    invocations = [
        InvocationRecord(
            tool_id="ast_a",
            version="1.0.0",
            namespace=NS_A,
            task_id="task-1",
            user_id="member-a",
            success=True,
            tokens_saved=200,
            timestamp=NOW - timedelta(minutes=30),
        ),
        InvocationRecord(
            tool_id="ast_b",
            version="1.0.0",
            namespace=NS_A,
            task_id="task-1",
            user_id="member-a",
            success=False,
            tokens_saved=0,
            timestamp=NOW - timedelta(minutes=20),
        ),
    ]
    engine = MetricsEngine(now_fn=lambda: NOW)
    overview = engine.overview(assets, records, invocations)
    kpis = overview.kpis
    assert kpis.total_tool_calls == 2
    assert kpis.reuse_success_calls == 1
    assert kpis.reuse_rate == pytest.approx(0.5)
    assert kpis.tokens_saved == 200
    assert kpis.work_hours_saved == pytest.approx(0.1)
    assert kpis.retrieval_hits == 2
    assert kpis.capture_filtered == 3
    assert kpis.dedup_intercepts == 2
    assert kpis.dedup_by_level == {"1": 1, "2": 1}

    new_total = sum(point.new_generations for point in overview.trends)
    reuse_total = sum(point.reuse_events for point in overview.trends)
    assert new_total == 2  # ast_b creation event + ast_a created_at fallback; ast_old out of window
    assert reuse_total == 1

    leaderboard = engine.leaderboard(assets, invocations)
    assert [row.tool_id for row in leaderboard] == ["ast_a", "ast_b"]
    assert leaderboard[0].reuse_count == 1
    assert leaderboard[0].success_rate == pytest.approx(1.0)
    assert leaderboard[1].reuse_count == 1
    assert leaderboard[1].success_rate == pytest.approx(0.0)


def test_record_invocation_cli_persists_and_updates_metrics(monkeypatch, tmp_path):
    created = run_bridge(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS_A,
        "--no-smoke",
    )
    tool_id = created["asset"]["tool_id"]
    stored_at = NOW - timedelta(minutes=10)
    first = run_bridge(
        monkeypatch,
        tmp_path,
        "record-invocation",
        "--tool-id",
        tool_id,
        "--namespace",
        NS_A,
        "--success",
        "--tokens-saved",
        "2000",
        "--timestamp",
        stored_at.isoformat(),
        "--task-id",
        "task-9",
        "--user-id",
        "member-a",
    )
    assert first["ok"] is True
    assert first["invocation"]["success"] is True
    assert first["invocation"]["tokens_saved"] == 2000
    assert first["invocation"]["version"] == "0.1.0"
    asset_store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        stored = asset_store.get_asset(NS_A, "normalize_phone_cn", "0.1.0")
        assert stored is not None
        assert stored.metrics.invoke_count == 1
        assert stored.metrics.success_count == 1
        assert stored.metrics.last_used_at is not None
    finally:
        asset_store.close()

    second = run_bridge(
        monkeypatch,
        tmp_path,
        "record-invocation",
        "--tool-id",
        tool_id,
        "--failure",
    )
    assert second["invocation"]["success"] is False
    asset_store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        stored = asset_store.get_asset(NS_A, "normalize_phone_cn", "0.1.0")
        assert stored is not None
        assert stored.metrics.invoke_count == 2
        assert stored.metrics.success_count == 1
    finally:
        asset_store.close()

    store = SqliteInvocationStore(tmp_path / "invocations.db")
    try:
        rows = store.list_invocations()
    finally:
        store.close()
    assert [row.success for row in rows] == [True, False]
    assert rows[0].timestamp == stored_at
    assert rows[0].version == "0.1.0"

    for argv, code in [
        (["--tool-id", "ast_missing"], "ASSET_NOT_FOUND"),
        (["--tool-id", tool_id, "--success", "--failure"], "INVALID_STATUS"),
        (["--tool-id", tool_id, "--tokens-saved", "-1"], "INVALID_TOKENS_SAVED"),
        (["--tool-id", tool_id, "--namespace", NS_B], "INVALID_NAMESPACE"),
        (["--tool-id", tool_id, "--timestamp", "not-a-time"], "INVALID_TIMESTAMP"),
        (["--tool-id", tool_id, "--version", "9.9.9"], "ASSET_NOT_FOUND"),
    ]:
        monkeypatch.setattr(sys, "stdout", _Stream())
        monkeypatch.setattr(sys, "stderr", _Stream())
        with pytest.raises(BridgeError) as excinfo:
            dsh_bridge.main(["--data-dir", str(tmp_path), "record-invocation", *argv])
        assert excinfo.value.code == code


def test_bridge_persists_session_id_on_audit_and_invocations(monkeypatch, tmp_path):
    """Search, ingest and invocation rows carry the bridge --session-id value."""
    created = run_bridge(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS_A,
        "--session-id",
        "sess-a",
        "--no-smoke",
    )
    tool_id = created["asset"]["tool_id"]

    hits = run_bridge(
        monkeypatch,
        tmp_path,
        "search",
        "normalize phone",
        "--namespace",
        NS_A,
        "--session-id",
        "sess-a",
    )
    assert [row["name"] for row in hits["results"]] == ["normalize_phone_cn"]

    recorded = run_bridge(
        monkeypatch,
        tmp_path,
        "record-invocation",
        "--tool-id",
        tool_id,
        "--namespace",
        NS_A,
        "--success",
        "--session-id",
        "sess-a",
    )
    assert recorded["invocation"]["session_id"] == "sess-a"

    records = read_audit_records(tmp_path)
    assert [row["event_type"] for row in records] == [
        "DEDUP_DECISION",
        "TOOL_ASSET_CREATED",
        "TOOL_REUSED",
    ]
    assert [row["actor"].get("session_id") for row in records] == ["sess-a"] * 3

    store = SqliteInvocationStore(tmp_path / "invocations.db")
    try:
        rows = store.list_invocations()
    finally:
        store.close()
    assert [row.session_id for row in rows] == ["sess-a"]


def test_live_dashboard_reads_persistent_invocations_across_restart_and_rbac(
    monkeypatch, tmp_path
):
    fixed_now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    created_a = run_bridge(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS_A,
        "--no-smoke",
    )
    run_bridge(
        monkeypatch,
        tmp_path,
        "record-invocation",
        "--tool-id",
        created_a["asset"]["tool_id"],
        "--namespace",
        NS_A,
        "--tokens-saved",
        "2000",
        "--timestamp",
        (fixed_now - timedelta(hours=1)).isoformat(),
    )
    created_b = run_bridge(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_us",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE_B,
        "--namespace",
        NS_B,
        "--no-smoke",
    )
    run_bridge(
        monkeypatch,
        tmp_path,
        "record-invocation",
        "--tool-id",
        created_b["asset"]["tool_id"],
        "--namespace",
        NS_B,
        "--tokens-saved",
        "100",
        "--timestamp",
        (fixed_now - timedelta(hours=1)).isoformat(),
    )

    asset_store = SqliteAssetStore(tmp_path / "registry.db")
    invocation_store = SqliteInvocationStore(tmp_path / "invocations.db")
    rbac = RoleBasedAccessControl()
    rbac.register_user("maint-1", UserRole.MAINTAINER, {NS_A, NS_B})
    rbac.register_user("member-a", UserRole.MEMBER, {NS_A})
    rbac.register_user("member-b", UserRole.MEMBER, {NS_B})
    api = DashboardApi(
        LiveDataSource(asset_store, invocation_store=invocation_store),
        rbac,
        engine=MetricsEngine(now_fn=lambda: fixed_now),
        now_fn=lambda: fixed_now,
        config=DashboardConfig(cache_ttl_sec=1.0),
    )
    try:
        overview = api.handle(
            "GET", "/api/v1/dashboard/overview", {"actor": "member-a"}
        )
        assert overview.status == 200
        kpis = overview.body["kpis"]
        assert kpis["total_tool_calls"] == 1
        assert kpis["reuse_success_calls"] == 1
        assert kpis["tokens_saved"] == 2000
        assert kpis["work_hours_saved"] == 1.0

        board_a = api.handle(
            "GET",
            "/api/v1/dashboard/leaderboard",
            {"actor": "member-a", "sort": "success_rate", "order": "desc"},
        )
        assert board_a.status == 200
        assert [row["tool_id"] for row in board_a.body["rows"]] == [
            created_a["asset"]["tool_id"]
        ]

        overview_b = api.handle(
            "GET", "/api/v1/dashboard/overview", {"actor": "member-b"}
        )
        assert overview_b.body["kpis"]["total_tool_calls"] == 1
        assert overview_b.body["kpis"]["tokens_saved"] == 100
        board_b = api.handle(
            "GET",
            "/api/v1/dashboard/leaderboard",
            {"actor": "member-b", "sort": "success_rate", "order": "desc"},
        )
        assert [row["tool_id"] for row in board_b.body["rows"]] == [
            created_b["asset"]["tool_id"]
        ]

        maint = api.handle("GET", "/api/v1/dashboard/overview", {"actor": "maint-1"})
        assert maint.body["kpis"]["total_tool_calls"] == 2
        assert maint.body["kpis"]["tokens_saved"] == 2100
    finally:
        api_assets = asset_store
        api_invocations = invocation_store
        api_assets.close()
        api_invocations.close()

    # Reopening the SQLite store simulates a dashboard server restart.
    reopened_assets = SqliteAssetStore(tmp_path / "registry.db")
    reopened_invocations = SqliteInvocationStore(tmp_path / "invocations.db")
    try:
        restarted = DashboardApi(
            LiveDataSource(reopened_assets, invocation_store=reopened_invocations),
            rbac,
            engine=MetricsEngine(now_fn=lambda: fixed_now),
            now_fn=lambda: fixed_now,
            config=DashboardConfig(cache_ttl_sec=1.0),
        )
        after = restarted.handle(
            "GET", "/api/v1/dashboard/overview", {"actor": "member-a"}
        )
        assert after.body["kpis"]["total_tool_calls"] == 1
        assert after.body["kpis"]["tokens_saved"] == 2000
    finally:
        reopened_assets.close()
        reopened_invocations.close()
