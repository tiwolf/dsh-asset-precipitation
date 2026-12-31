"""Activity Stream tests.

Covers the goal-facing contract: business-semantic badge mapping with nested
``trigger_source``, safe localized reason messages, cursor pagination in both
directions without gaps or duplicates, filters and namespace scoping, strict
RBAC isolation, live (uncached) delivery, validation, and the bridge's real
audit records flowing into the dashboard endpoint.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from benchmarks.baseline_stubs import build_tool_asset
from bridge.dsh_bridge import main as bridge_main
from core.models import AuditActor, AuditTarget, ToolStatus, UserRole
from dashboard.activity_stream import (
    BADGE_FALSE_TRIGGER_BLOCKED,
    BADGE_NEW_PRECIPITATED,
    BADGE_REUSE_SUCCESS,
    ActivityStreamBuilder,
    build_activity_stream,
)
from dashboard.api import DashboardApi, StaticDataSource
from dashboard.metrics import DashboardConfig
from dashboard.models import ActivityStreamConfig
from governance.audit import AuditChain, AuditWriter, SqliteAuditLog
from governance.rbac import RoleBasedAccessControl

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
NS = "team_demo/proj_demo"
TOOL_CODE = (
    "def normalize_phone_cn(phone: str) -> str:\n"
    "    '''Normalize a mainland China mobile phone number.'''\n"
    "    digits = ''.join(ch for ch in phone if ch.isdigit())\n"
    "    return digits[-11:]\n"
)
UNSAFE_CODE = (
    "import os\n"
    "def wipe_tree(path: str) -> str:\n"
    "    '''Delete a directory tree.'''\n"
    "    os.system('rm -rf /')\n"
    "    return path\n"
)


def make_asset(
    tool_id: str,
    name: str,
    namespace: str = "ns_a",
    version: str = "1.0.0",
    status: ToolStatus = ToolStatus.VERIFIED,
    owner_id: str = "member-a",
):
    """Build one contract-valid asset for name/version resolution."""
    return build_tool_asset(
        tool_id=tool_id,
        namespace=namespace,
        name=name,
        version=version,
        summary=f"Runs {name} for activity stream tests.",
        code="def run(x):\n    return x\n",
        domain="data_processing",
    ).model_copy(update={"status": status, "owner_id": owner_id})


def make_record(
    event_type: str,
    template: dict,
    timestamp: datetime,
    *,
    audit_id: str,
    tool_id: str | None = "ast_a",
    namespace: str | None = "ns_a",
    version: str | None = "1.0.0",
    user_id: str = "member-a",
    task_id: str | None = "task-1",
) -> dict:
    """Build one audit record in AuditWriter.written_records() shape."""
    detail = {"stage": event_type}
    detail.update(template)
    return {
        "audit_id": audit_id,
        "prev_record_hash": "0" * 64,
        "record_hash": "0" * 64,
        "timestamp": timestamp.isoformat(),
        "event_type": event_type,
        "actor": {"user_id": user_id, "role": "Member", "task_id": task_id},
        "target": {"tool_id": tool_id, "version": version, "namespace": namespace},
        "sanitized_detail": detail,
    }


def _item(page, audit_id: str) -> dict:
    for item in page.model_dump(mode="json")["items"]:
        if item["audit_id"] == audit_id:
            return item
    raise AssertionError(f"missing item {audit_id}")


# ---------------------------------------------------------------------------
# Builder: classification, labels, reasons, fields
# ---------------------------------------------------------------------------


def test_builder_maps_reuse_new_and_blocked_with_business_semantics():
    assets = [
        make_asset("ast_a", "export_csv"),
        make_asset("ast_new", "parse_invoice", version="0.2.0"),
    ]
    t = NOW
    records = [
        make_record(
            "TOOL_REUSED",
            {"score": 0.94, "rank": 1, "saved_tokens_est": 4321},
            t - timedelta(seconds=10),
            audit_id="aud_retrieval",
        ),
        make_record(
            "DEDUP_DECISION",
            {"action": "ACTION_REUSE_INC", "level": 1},
            t - timedelta(seconds=20),
            audit_id="aud_dedup",
        ),
        make_record(
            "TOOL_ASSET_CREATED",
            {"action": "ACTION_CREATE_NEW", "protocol": "native_python"},
            t - timedelta(seconds=30),
            audit_id="aud_new",
            tool_id="ast_new",
            version="0.2.0",
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {
                "reason": "FILTER_INSUFFICIENT_INVOKE_COUNT",
                "execution_status": "SUCCESS",
                "invoke_count": 1,
                "min_invoke_count": 2,
                "tool_name": "tiny_tool",
            },
            t - timedelta(seconds=40),
            audit_id="aud_filter",
            tool_id=None,
        ),
    ]
    page = ActivityStreamBuilder(assets).build(records, lang="zh")
    assert [item["audit_id"] for item in page.model_dump()["items"]] == [
        "aud_retrieval",
        "aud_dedup",
        "aud_new",
        "aud_filter",
    ]

    retrieval = _item(page, "aud_retrieval")
    assert retrieval["badge_type"] == BADGE_REUSE_SUCCESS
    assert retrieval["sub_type_label"] == "检索复用命中"
    assert retrieval["saved_tokens_est"] == 4321
    assert retrieval["tool_name"] == "export_csv"
    assert retrieval["tool_version"] == "1.0.0"
    assert retrieval["trigger_source"] == {
        "task_id": "task-1",
        "actor_name": "member-a",
        "namespace": "ns_a",
    }
    assert retrieval["reason_message"] is None

    dedup = _item(page, "aud_dedup")
    assert dedup["badge_type"] == BADGE_REUSE_SUCCESS
    assert dedup["sub_type_label"] == "沉淀去重复用"
    assert dedup["saved_tokens_est"] == 2000

    new = _item(page, "aud_new")
    assert new["badge_type"] == BADGE_NEW_PRECIPITATED
    assert new["sub_type_label"] == "首次沉淀入库"
    assert new["tool_name"] == "parse_invoice"
    assert new["tool_version"] == "0.2.0"
    assert new["saved_tokens_est"] == 0

    filtered = _item(page, "aud_filter")
    assert filtered["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert filtered["tool_id"] is None
    assert filtered["tool_name"] == "tiny_tool"
    assert filtered["reason_message"] == "同任务仅调用 1 次，未达捕获阈值"


def test_builder_covers_all_false_trigger_reason_families():
    records = [
        make_record(
            "TOOL_LAZY_MOUNTED",
            {"status": "FAILED", "error_code": "ERR_PARAM_MISSING"},
            NOW - timedelta(seconds=60),
            audit_id="aud_param",
        ),
        make_record(
            "TOOL_LAZY_MOUNTED",
            {"status": "FAILED", "error_code": "ERR_ASSET_NOT_FOUND"},
            NOW - timedelta(seconds=50),
            audit_id="aud_not_found",
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {"reason": "FILTER_NOT_SUCCESS", "execution_status": "FAILED"},
            NOW - timedelta(seconds=40),
            audit_id="aud_not_success",
            tool_id=None,
        ),
        make_record(
            "TOOL_SANITIZE_BLOCKED",
            {
                "tool_name": "secret_tool",
                "block_reason": "SEC_HARDCODED_SECRET: api_key='sk-live-secret' @ line 2",
                "gate_status": "BLOCKED",
            },
            NOW - timedelta(seconds=30),
            audit_id="aud_secret",
            tool_id=None,
        ),
        make_record(
            "TOOL_SANITIZE_BLOCKED",
            {
                "tool_name": "wipe_tree",
                "block_reason": "SEC_RM_RF: unrestricted rm -rf @ line 3",
                "gate_status": "BLOCKED",
            },
            NOW - timedelta(seconds=20),
            audit_id="aud_security",
            tool_id=None,
        ),
        make_record(
            "TOOL_LAZY_MOUNTED",
            {"mount_status": "MOUNTED"},
            NOW - timedelta(seconds=10),
            audit_id="aud_mount_ok",
        ),
    ]
    page = ActivityStreamBuilder([]).build(records, lang="zh")
    assert _item(page, "aud_param")["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert _item(page, "aud_param")["reason_message"] == "复用参数校验失败，已回退原工具"
    assert _item(page, "aud_not_found")["reason_message"] == "复用目标资产不存在，已回退原工具"
    not_success = _item(page, "aud_not_success")
    assert not_success["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert "FAILED" in not_success["reason_message"]
    assert "非 SUCCESS" in not_success["reason_message"]
    secret = _item(page, "aud_secret")
    assert secret["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert secret["reason_message"] == "命中硬编码密钥规则并已阻断"
    security = _item(page, "aud_security")
    assert security["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert security["reason_message"] == "命中静态安全风险规则并已阻断"
    mount_ok = _item(page, "aud_mount_ok")
    assert mount_ok["badge_type"] == BADGE_REUSE_SUCCESS
    assert mount_ok["sub_type_label"] == "检索复用命中"


def test_builder_ignores_unrelated_events_and_never_leaks_sensitive_detail():
    records = [
        make_record(
            "TOOL_STATUS_CHANGED",
            {"secret": "sk-live-secret", "raw_code": "os.system('rm -rf /')"},
            NOW,
            audit_id="aud_irrelevant",
        ),
        make_record(
            "TOOL_SANITIZE_BLOCKED",
            {
                "tool_name": "bad",
                "block_reason": "SEC_HARDCODED_SECRET: token='sk-live-secret'",
                "raw_code": "API_KEY = 'sk-live-secret'",
            },
            NOW - timedelta(seconds=1),
            audit_id="aud_blocked",
            tool_id=None,
        ),
    ]
    page = ActivityStreamBuilder([]).build(records, lang="zh")
    assert [item.audit_id for item in page.items] == ["aud_blocked"]
    dumped = json.dumps(page.model_dump(mode="json"), ensure_ascii=False)
    assert "sk-live-secret" not in dumped
    assert "raw_code" not in dumped
    assert "API_KEY" not in dumped
    assert set(page.items[0].model_dump()) == {
        "audit_id",
        "occurred_at",
        "badge_type",
        "sub_type_label",
        "tool_id",
        "tool_name",
        "tool_version",
        "trigger_source",
        "saved_tokens_est",
        "reason_message",
    }


def test_builder_localizes_labels_and_reasons_in_english():
    records = [
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {"reason": "FILTER_INSUFFICIENT_INVOKE_COUNT", "invoke_count": 1},
            NOW,
            audit_id="aud_block",
            tool_id=None,
        )
    ]
    page = ActivityStreamBuilder([]).build(records, lang="en")
    item = _item(page, "aud_block")
    assert item["sub_type_label"] == "Capture filter rejected"
    assert item["reason_message"] == "Invoked only 1 time(s) in this task, below the capture threshold"


# ---------------------------------------------------------------------------
# Builder: filters, namespace, pagination, config
# ---------------------------------------------------------------------------


def _pagination_records():
    return [
        make_record(
            "TOOL_REUSED",
            {"score": 0.9, "rank": 1},
            NOW - timedelta(minutes=i),
            audit_id=f"aud_0{i}",
        )
        for i in range(1, 6)
    ]


def test_builder_older_pagination_has_no_duplicates_or_gaps():
    builder = ActivityStreamBuilder([make_asset("ast_a", "export_csv")])
    records = _pagination_records()
    seen: list[str] = []
    page = builder.build(records, limit=2)
    seen.extend(item.audit_id for item in page.items)
    assert seen == ["aud_01", "aud_02"]
    assert page.latest_cursor == "aud_01"
    cursor = page.next_older_cursor
    assert cursor == "aud_02"
    while cursor:
        page = builder.build(records, limit=2, cursor=cursor, direction="older")
        seen.extend(item.audit_id for item in page.items)
        cursor = page.next_older_cursor
    assert seen == ["aud_01", "aud_02", "aud_03", "aud_04", "aud_05"]
    assert len(set(seen)) == len(seen)


def test_builder_newer_polling_advances_without_skipping_records():
    builder = ActivityStreamBuilder([make_asset("ast_a", "export_csv")])
    records = _pagination_records()
    # Cursor points at aud_04; newer records are aud_03, aud_02, aud_01.
    seen: list[str] = []
    cursor = "aud_04"
    for _ in range(4):
        page = builder.build(records, limit=2, cursor=cursor, direction="newer")
        seen.extend(item.audit_id for item in page.items)
        cursor = page.latest_cursor
        if cursor == "aud_01":
            break
    assert sorted(seen) == ["aud_01", "aud_02", "aud_03"]
    assert len(set(seen)) == len(seen)
    idle = builder.build(records, limit=2, cursor="aud_01", direction="newer")
    assert idle.items == []
    assert idle.latest_cursor == "aud_01"


def test_builder_filters_namespace_and_rejects_invalid_arguments():
    records = [
        make_record(
            "TOOL_REUSED",
            {"saved_tokens_est": 10},
            NOW,
            audit_id="aud_a",
            namespace="ns_a",
        ),
        make_record(
            "TOOL_ASSET_CREATED",
            {"action": "ACTION_CREATE_NEW"},
            NOW - timedelta(seconds=1),
            audit_id="aud_b",
            namespace="ns_b",
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {"reason": "FILTER_NO_CONTRACT"},
            NOW - timedelta(seconds=2),
            audit_id="aud_c",
            namespace="ns_a",
            tool_id=None,
        ),
    ]
    builder = ActivityStreamBuilder([])
    assert [i.audit_id for i in builder.build(records, filter_type="REUSE_ONLY").items] == ["aud_a"]
    assert [i.audit_id for i in builder.build(records, filter_type="ANOMALY_ONLY").items] == ["aud_c"]
    assert [i.audit_id for i in builder.build(records, namespace="ns_b").items] == ["aud_b"]

    with pytest.raises(ValueError):
        builder.build(records, limit=0)
    with pytest.raises(ValueError):
        builder.build(records, limit=101)
    with pytest.raises(ValueError):
        builder.build(records, direction="sideways")
    with pytest.raises(ValueError):
        builder.build(records, filter_type="UNKNOWN")
    with pytest.raises(ValueError):
        builder.build(records, cursor="missing-cursor")


def test_activity_stream_config_validation():
    assert ActivityStreamConfig().default_limit == 50
    assert DashboardConfig().activity_stream_limit == 50
    with pytest.raises(ValueError):
        ActivityStreamConfig(default_limit=0)
    with pytest.raises(ValueError):
        ActivityStreamConfig(default_limit=101)
    with pytest.raises(ValueError):
        ActivityStreamConfig(tokens_per_fresh_tool=0)
    with pytest.raises(ValueError):
        DashboardConfig(activity_stream_limit=0)
    with pytest.raises(ValueError):
        DashboardConfig(activity_stream_limit=101)
    page = build_activity_stream([], limit=3, lang="en")
    assert page.items == []
    assert page.next_older_cursor is None
    assert page.latest_cursor is None


# ---------------------------------------------------------------------------
# API: RBAC, payload, validation, live delivery
# ---------------------------------------------------------------------------


class _DataSource:
    """Mutable data source so tests can append records between requests."""

    def __init__(self, assets=None, records=None):
        self.assets = list(assets or [])
        self.records = list(records or [])

    def get_assets(self):
        return list(self.assets)

    def get_audit_records(self):
        return list(self.records)

    def get_invocations(self):
        return []

    def get_review_events(self):
        return []

    def get_smoke_reports(self):
        return {}


def make_api(source, role_users, config=None) -> DashboardApi:
    """Assemble a DashboardApi with an RBAC table around a data source."""
    rbac = RoleBasedAccessControl()
    for user_id, role, namespaces in role_users:
        rbac.register_user(user_id, role, namespaces)
    return DashboardApi(source, rbac, config=config, now_fn=lambda: NOW)


def _stream_fixture():
    assets = [
        make_asset("ast_a", "export_csv", namespace="ns_a", owner_id="member-a"),
        make_asset("ast_b", "scrape_web", namespace="ns_b", owner_id="other-user"),
    ]
    records = [
        make_record(
            "TOOL_REUSED",
            {"score": 0.93, "rank": 1, "saved_tokens_est": 900},
            NOW - timedelta(minutes=1),
            audit_id="aud_a_reuse",
            tool_id="ast_a",
            namespace="ns_a",
            user_id="member-a",
        ),
        make_record(
            "TOOL_ASSET_CREATED",
            {"action": "ACTION_CREATE_NEW"},
            NOW - timedelta(minutes=2),
            audit_id="aud_b_new",
            tool_id="ast_b",
            namespace="ns_b",
            user_id="other-user",
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {"reason": "FILTER_NO_CONTRACT", "tool_name": "b_tool"},
            NOW - timedelta(minutes=3),
            audit_id="aud_b_block",
            tool_id=None,
            namespace="ns_b",
            user_id="other-user",
        ),
        # Own-actor record outside the member's namespace/tools: must stay hidden.
        make_record(
            "TOOL_REUSED",
            {"tool_name": "hidden_cross_ns"},
            NOW - timedelta(minutes=4),
            audit_id="aud_member_cross",
            tool_id="ast_b",
            namespace="ns_b",
            user_id="member-a",
        ),
        # Unscoped own-actor record: must stay hidden under strict scope.
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {"reason": "FILTER_NO_CONTRACT", "tool_name": "unscoped"},
            NOW - timedelta(minutes=5),
            audit_id="aud_member_unscoped",
            tool_id=None,
            namespace=None,
            user_id="member-a",
        ),
    ]
    return assets, records


def test_api_activity_stream_payload_uses_nested_trigger_source():
    assets, records = _stream_fixture()
    api = make_api(
        StaticDataSource(assets=assets, audit_records=records),
        [
            ("maint-1", UserRole.MAINTAINER, {"ns_a", "ns_b"}),
            ("member-a", UserRole.MEMBER, {"ns_a"}),
        ],
    )
    response = api.handle("GET", "/api/v1/dashboard/activity-stream", {"actor": "maint-1"})
    assert response.status == 200
    body = response.body
    assert set(body) == {"items", "next_older_cursor", "latest_cursor"}
    assert body["latest_cursor"] == "aud_a_reuse"
    assert len(body["items"]) == 5
    reuse = _item_from_body(body, "aud_a_reuse")
    assert reuse["badge_type"] == BADGE_REUSE_SUCCESS
    assert reuse["trigger_source"] == {
        "task_id": "task-1",
        "actor_name": "member-a",
        "namespace": "ns_a",
    }
    assert "namespace" not in reuse
    assert "actor_name" not in reuse
    assert "task_id" not in reuse
    assert reuse["reason_message"] is None
    blocked = _item_from_body(body, "aud_b_block")
    assert blocked["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert blocked["reason_message"]
    assert "generated_at" not in body


def _item_from_body(body: dict, audit_id: str) -> dict:
    for item in body["items"]:
        if item["audit_id"] == audit_id:
            return item
    raise AssertionError(f"missing item {audit_id}")


def test_api_activity_stream_member_rbac_is_strictly_namespace_scoped():
    assets, records = _stream_fixture()
    api = make_api(
        StaticDataSource(assets=assets, audit_records=records),
        [
            ("maint-1", UserRole.MAINTAINER, {"ns_a", "ns_b"}),
            ("member-a", UserRole.MEMBER, {"ns_a"}),
        ],
    )
    member = api.handle("GET", "/api/v1/dashboard/activity-stream", {"actor": "member-a"})
    assert member.status == 200
    ids = [item["audit_id"] for item in member.body["items"]]
    assert ids == ["aud_a_reuse"]
    # Even explicitly requesting another namespace yields nothing.
    cross = api.handle(
        "GET",
        "/api/v1/dashboard/activity-stream",
        {"actor": "member-a", "namespace": "ns_b"},
    )
    assert cross.status == 200
    assert cross.body["items"] == []


def test_api_activity_stream_requires_authentication_and_known_actor():
    source = StaticDataSource()
    api = make_api(source, [("maint-1", UserRole.MAINTAINER, {"ns_a"})])

    anonymous = api.handle("GET", "/api/v1/dashboard/activity-stream", {})
    assert anonymous.status == 401
    assert anonymous.body["error_code"] == "ERR_DASHBOARD_NO_ACTOR"

    ghost = api.handle("GET", "/api/v1/dashboard/activity-stream", {"actor": "ghost"})
    assert ghost.status == 403
    assert ghost.body["error_code"] == "ERR_RBX_USER_UNKNOWN"

    assert api.handle(
        "POST", "/api/v1/dashboard/activity-stream", {"actor": "maint-1"}, {}
    ).status == 404


def test_api_activity_stream_query_validation_filters_and_cursor():
    assets = [make_asset("ast_a", "export_csv", namespace="ns_a", owner_id="member-a")]
    records = [
        make_record("TOOL_REUSED", {"saved_tokens_est": 100}, NOW, audit_id="aud_1"),
        make_record(
            "TOOL_ASSET_CREATED",
            {"action": "ACTION_CREATE_NEW"},
            NOW - timedelta(seconds=1),
            audit_id="aud_2",
        ),
        make_record(
            "TOOL_CAPTURE_REJECTED",
            {"reason": "FILTER_NO_CONTRACT"},
            NOW - timedelta(seconds=2),
            audit_id="aud_3",
            tool_id=None,
        ),
        make_record(
            "TOOL_REUSED",
            {"saved_tokens_est": 200},
            NOW - timedelta(seconds=3),
            audit_id="aud_4",
        ),
    ]
    api = make_api(
        StaticDataSource(assets=assets, audit_records=records),
        [("maint-1", UserRole.MAINTAINER, {"ns_a"})],
    )
    for bad in ("0", "-1", "101", "abc"):
        response = api.handle(
            "GET",
            "/api/v1/dashboard/activity-stream",
            {"actor": "maint-1", "limit": bad},
        )
        assert response.status == 400, bad
        assert response.body["error_code"] == "ERR_CALLER_INPUT_INVALID_ARG"

    first = api.handle(
        "GET", "/api/v1/dashboard/activity-stream", {"actor": "maint-1", "limit": "2"}
    )
    assert [i["audit_id"] for i in first.body["items"]] == ["aud_1", "aud_2"]
    assert first.body["next_older_cursor"] == "aud_2"
    second = api.handle(
        "GET",
        "/api/v1/dashboard/activity-stream",
        {
            "actor": "maint-1",
            "limit": "2",
            "cursor": "aud_2",
            "direction": "older",
        },
    )
    assert [i["audit_id"] for i in second.body["items"]] == ["aud_3", "aud_4"]
    assert second.body["next_older_cursor"] is None

    reuse_only = api.handle(
        "GET",
        "/api/v1/dashboard/activity-stream",
        {"actor": "maint-1", "filter_type": "REUSE_ONLY"},
    )
    assert [i["audit_id"] for i in reuse_only.body["items"]] == ["aud_1", "aud_4"]
    anomaly_only = api.handle(
        "GET",
        "/api/v1/dashboard/activity-stream",
        {"actor": "maint-1", "filter_type": "ANOMALY_ONLY"},
    )
    assert [i["audit_id"] for i in anomaly_only.body["items"]] == ["aud_3"]

    for bad_filter in ("BOGUS",):
        response = api.handle(
            "GET",
            "/api/v1/dashboard/activity-stream",
            {"actor": "maint-1", "filter_type": bad_filter},
        )
        assert response.status == 400
        assert response.body["error_code"] == "ERR_CALLER_INPUT_INVALID_ARG"
    bad_direction = api.handle(
        "GET",
        "/api/v1/dashboard/activity-stream",
        {"actor": "maint-1", "direction": "up"},
    )
    assert bad_direction.status == 400


def test_api_activity_stream_is_live_not_cached():
    assets = [make_asset("ast_a", "export_csv", namespace="ns_a", owner_id="member-a")]
    source = _DataSource(assets=assets, records=[])
    api = make_api(
        source,
        [("maint-1", UserRole.MAINTAINER, {"ns_a"})],
        config=DashboardConfig(cache_ttl_sec=600.0),
    )
    first = api.handle("GET", "/api/v1/dashboard/activity-stream", {"actor": "maint-1"})
    assert first.status == 200
    assert first.body["items"] == []

    source.records.append(
        make_record(
            "TOOL_REUSED",
            {"score": 0.88, "rank": 1, "saved_tokens_est": 300},
            NOW,
            audit_id="aud_fresh",
            tool_id="ast_a",
            namespace="ns_a",
        )
    )
    second = api.handle("GET", "/api/v1/dashboard/activity-stream", {"actor": "maint-1"})
    assert second.status == 200
    assert [i["audit_id"] for i in second.body["items"]] == ["aud_fresh"]
    assert second.body["items"][0]["tool_name"] == "export_csv"


# ---------------------------------------------------------------------------
# Bridge + shared audit chain end to end
# ---------------------------------------------------------------------------


class _Stream:
    """Minimal text stream stand-in understood by the bridge entry point."""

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
    """Run the bridge in-process against a private data dir."""
    out = _Stream()
    err = _Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    rc = bridge_main(["--data-dir", str(data_dir), *argv])
    assert err.text == ""
    assert rc == 0
    return json.loads(out.text)


def test_bridge_audit_chain_feeds_activity_stream_end_to_end(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    sink = SqliteAuditLog(data_dir / "audit_log.db")
    writer = AuditWriter(sink, batch_size=1)
    writer.append(
        "TOOL_STATUS_CHANGED",
        AuditActor(user_id="maint-1", role=UserRole.MAINTAINER),
        AuditTarget(tool_id=None, namespace=None),
        {"stage": "status"},
    )
    rejected = run_bridge(
        monkeypatch,
        data_dir,
        "capture",
        "--tool-name",
        "foo_tool",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS,
        "--invoke-count",
        "1",
    )
    assert rejected["accepted"] is False
    assert rejected["reason"] == "FILTER_INSUFFICIENT_INVOKE_COUNT"
    created = run_bridge(
        monkeypatch,
        data_dir,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS,
        "--no-smoke",
    )
    assert created["decision"]["action"] == "ACTION_CREATE_NEW"
    assert created["created"] is True
    reused = run_bridge(
        monkeypatch,
        data_dir,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS,
        "--no-smoke",
    )
    assert reused["decision"]["action"] == "ACTION_REUSE_INC"
    blocked = run_bridge(
        monkeypatch,
        data_dir,
        "ingest",
        "--tool-name",
        "wipe_tree",
        "--protocol",
        "native_python",
        "--code",
        UNSAFE_CODE,
        "--namespace",
        NS,
        "--no-smoke",
    )
    assert blocked["gate"] == "BLOCKED"
    searched = run_bridge(
        monkeypatch, data_dir, "search", "normalize phone", "--namespace", NS
    )
    assert len(searched["results"]) == 1
    after = writer.append(
        "REVIEW_CALLBACK_APPLIED",
        AuditActor(user_id="maint-1", role=UserRole.MAINTAINER),
        AuditTarget(tool_id=None, namespace=None),
        {"stage": "review"},
    )
    assert after.audit_id == "aud_00000008"

    records = sink.all_records()
    sink.close()
    assert [r["event_type"] for r in records] == [
        "TOOL_STATUS_CHANGED",
        "TOOL_CAPTURE_REJECTED",
        "DEDUP_DECISION",
        "TOOL_ASSET_CREATED",
        "DEDUP_DECISION",
        "TOOL_SANITIZE_BLOCKED",
        "TOOL_REUSED",
        "REVIEW_CALLBACK_APPLIED",
    ]
    assert [r["audit_id"] for r in records] == [f"aud_{i:08d}" for i in range(1, 9)]
    assert AuditChain.verify_records(records) is None

    from registry.asset_store import SqliteAssetStore

    store = SqliteAssetStore(data_dir / "registry.db")
    try:
        store_assets = store.list_assets()
    finally:
        store.close()
    api = make_api(
        StaticDataSource(assets=store_assets, audit_records=records),
        [("maint-1", UserRole.MAINTAINER, {NS})],
    )
    response = api.handle("GET", "/api/v1/dashboard/activity-stream", {"actor": "maint-1"})
    assert response.status == 200
    items = response.body["items"]
    assert [i["audit_id"] for i in items] == [
        "aud_00000007",
        "aud_00000006",
        "aud_00000005",
        "aud_00000004",
        "aud_00000002",
    ]
    assert items[0]["badge_type"] == BADGE_REUSE_SUCCESS
    assert items[0]["tool_name"] == "normalize_phone_cn"
    assert items[0]["trigger_source"]["namespace"] == NS
    assert items[1]["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert items[1]["reason_message"] == "命中静态安全风险规则并已阻断"
    assert items[2]["badge_type"] == BADGE_REUSE_SUCCESS
    assert items[2]["sub_type_label"] == "沉淀去重复用"
    assert items[3]["badge_type"] == BADGE_NEW_PRECIPITATED
    assert items[3]["sub_type_label"] == "首次沉淀入库"
    assert items[4]["badge_type"] == BADGE_FALSE_TRIGGER_BLOCKED
    assert items[4]["reason_message"] == "同任务仅调用 1 次，未达捕获阈值"

    verify = api.handle("GET", "/api/v1/dashboard/audit/verify", {"actor": "maint-1"})
    assert verify.status == 200
    assert verify.body == {"intact": True, "record_count": 8, "divergent_index": None}
