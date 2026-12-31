"""Session 9 governance tests: T6.1 org handover, T6.2 audit chain, T6.6 workbench.

Pins the contract rules from ``integrations/docs/ARCHITECTURE_CONTRACTS.md``
§五 (tamper-evident audit) and the T6.1/T6.6 behavioral requirements from
``integrations/docs/PHASE1_PROMPTS.md``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.errors import PrecipitationError
from core.models import (
    GENESIS_HASH,
    AuditActor,
    AuditMeta,
    AuditTarget,
    InvocationRecord,
    Protocol,
    ReviewAction,
    ReviewEvent,
    ReviewEventType,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolRuntime,
    ToolStatus,
    UserRole,
    Visibility,
)
from governance.audit import AuditChain, AuditWriter, RingBufferSink, ROIReporter
from governance.rbac import RoleBasedAccessControl
from governance.review_workbench import (
    CLIQueueNotifier,
    ReviewWorkbench,
    WebhookCardAdapter,
    WorkbenchConfig,
)

NOW = datetime(2026, 12, 29, 3, 0, 0, tzinfo=timezone.utc)
SHA = "a" * 64


def make_asset(**overrides) -> ToolAsset:
    """A contract-valid ToolAsset with per-test overrides."""
    base = dict(
        tool_id="ast_9f8e7d6c5b4a3f2e1d0c9b8a",
        namespace="team_data/proj_etl",
        name="clean_csv_outliers",
        version="1.2.0",
        status=ToolStatus.VERIFIED,
        visibility=Visibility.TEAM,
        owner_id="user-42",
        maintainer_group="team_data",
        classification=ToolClassification(
            domain="data_processing",
            protocol=Protocol.NATIVE_PYTHON,
            tags=["csv", "stats"],
        ),
        contract=ToolContract(
            summary="Drop values beyond sigma standard deviations from the mean.",
            input_schema={"type": "object", "properties": {"rows": {"type": "array"}}, "required": ["rows"]},
            output_schema={"type": "array"},
        ),
        runtime=ToolRuntime(language="python", timeout_sec=30),
        artifact={
            "artifact_uri": "local://snapshots/ast_9f8e7d6c5b4a3f2e1d0c9b8a/1.2.0",
            "ast_sha256": SHA,
        },
        audit_meta=AuditMeta(source_task_id="task-7", created_at=NOW, updated_at=NOW),
    )
    base.update(overrides)
    return ToolAsset(**base)


def make_actor(user_id: str = "user-42", role: UserRole = UserRole.MEMBER) -> AuditActor:
    return AuditActor(user_id=user_id, role=role, task_id="task-7")


def make_target(**overrides) -> AuditTarget:
    base = dict(tool_id="ast_9f8e7d6c5b4a3f2e1d0c9b8a", version="1.2.0", namespace="team_data/proj_etl")
    base.update(overrides)
    return AuditTarget(**base)


# ---------------------------------------------------------------------------
# T6.1 — organization-boundary custody handover
# ---------------------------------------------------------------------------


def test_sync_member_removed_transfers_team_and_org_assets():
    """team/org assets stay in namespace; custody moves to maintainer_group."""
    rbac = RoleBasedAccessControl()
    assets = [
        make_asset(tool_id="ast_team1", visibility=Visibility.TEAM),
        make_asset(tool_id="ast_org1", visibility=Visibility.ORG),
        make_asset(tool_id="ast_priv1", visibility=Visibility.PRIVATE),
    ]
    report = rbac.sync_member_removed("user-42", "team_data/proj_etl", assets)
    assert report.change == "member_removed"
    assert set(report.transferred) == {"ast_team1", "ast_org1"}
    assert "ast_priv1" not in report.transferred  # private retained-by-owner
    assert report.affected_namespaces == ["team_data/proj_etl"]
    assert {a.owner_id for a in report.updated_assets} == {"team_data"}
    assert set(a.tool_id for a in report.updated_assets) == {"ast_team1", "ast_org1"}


def test_sync_member_removed_demotes_and_strips_governance():
    """A removed maintainer loses governance rights entirely."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("user-42", UserRole.MAINTAINER, namespaces={"team_data"})
    asset = make_asset(visibility=Visibility.TEAM)
    assert rbac.can_govern("user-42", asset) is True
    report = rbac.sync_member_removed(
        "user-42", "team_data/proj_etl", [asset], maintainers={"user-99"}
    )
    # Demoted to Member with the removed namespace stripped from visibility.
    assert rbac.can_govern("user-42", asset) is False
    record = rbac._user("user-42")
    assert record is not None and record.role is UserRole.MEMBER
    assert "team_data/proj_etl" not in record.namespaces
    assert report.updated_assets[0].owner_id == "team_data"


def test_sync_member_offboarded_transfers_across_namespaces():
    """Off-boarding aggregates every namespace the member owned assets in."""
    rbac = RoleBasedAccessControl()
    assets = [
        make_asset(tool_id="ast_a", namespace="ns_alpha", visibility=Visibility.TEAM),
        make_asset(tool_id="ast_b", namespace="ns_beta", visibility=Visibility.ORG),
        make_asset(tool_id="ast_c", namespace="ns_alpha", visibility=Visibility.PRIVATE),
    ]
    report = rbac.sync_member_offboarded("user-42", assets)
    assert report.change == "member_offboarded"
    assert set(report.transferred) == {"ast_a", "ast_b"}
    assert set(report.affected_namespaces) == {"ns_alpha", "ns_beta"}
    assert rbac._user("user-42") is None


def test_unknown_user_cannot_view_or_govern():
    rbac = RoleBasedAccessControl()
    asset = make_asset(visibility=Visibility.PRIVATE)
    assert rbac.can_view("ghost", asset) is False
    assert rbac.can_govern("ghost", asset) is False


# ---------------------------------------------------------------------------
# T6.2 — tamper-evident audit chain
# ---------------------------------------------------------------------------


def test_audit_chain_intact_after_appends(tmp_path):
    sink = RingBufferSink(tmp_path / "audit.db", capacity=100)
    writer = AuditWriter(sink, batch_size=10)
    for i in range(5):
        writer.append(f"EVT_{i}", make_actor(), make_target(), {"step": i}, timestamp=NOW)
    writer.flush(force=True)
    assert writer.verify_chain_integrity() is True
    records = writer.written_records()
    assert records[0]["prev_record_hash"] == GENESIS_HASH
    assert records[1]["prev_record_hash"] == records[0]["record_hash"]
    # The sink retained every record and its chain verifies independently.
    assert len(sink.all_records()) == 5
    assert sink.verify_chain(sink.all_records()) is True
    sink.close()


def test_audit_chain_detects_tampered_detail(tmp_path):
    sink = RingBufferSink(tmp_path / "audit.db", capacity=100)
    writer = AuditWriter(sink, batch_size=10)
    for i in range(4):
        writer.append(f"EVT_{i}", make_actor(), make_target(), {"step": i}, timestamp=NOW)
    records = writer.written_records()
    assert AuditChain.verify_chain_integrity(records) is True
    # Tamper with the second record's detail: the forward hash no longer matches.
    tampered = [dict(r) for r in records]
    tampered[1]["sanitized_detail"] = {"step": 999}
    assert AuditChain.verify_chain_integrity(tampered) is False
    assert AuditChain.verify_records(tampered) == 1
    sink.close()


def test_audit_detail_is_redacted_before_write(tmp_path):
    """Zero plaintext secrets reach the sink (Fail-Close logging rule)."""
    sink = RingBufferSink(tmp_path / "audit.db", capacity=100)
    writer = AuditWriter(sink, batch_size=10)
    secret = "sk-liveabcdefghijklmnop1234"
    record = writer.append(
        "TOOL_PRECIPITATED",
        make_actor(),
        make_target(),
        {"credential": secret, "note": "ok"},
        timestamp=NOW,
    )
    # The in-memory record and the persisted sink both carry the placeholder.
    assert secret not in record.sanitized_detail["credential"]
    assert record.sanitized_detail["credential"].startswith("${TOOL_")
    writer.flush(force=True)
    stored_json = str(sink.all_records())
    assert secret not in stored_json
    sink.close()


def test_ring_buffer_evicts_oldest_beyond_capacity(tmp_path):
    sink = RingBufferSink(tmp_path / "audit.db", capacity=3)
    writer = AuditWriter(sink, batch_size=1)
    for i in range(5):
        writer.append(f"EVT_{i}", make_actor(), make_target(), {"step": i}, timestamp=NOW)
    retained = sink.all_records()
    assert len(retained) == 3
    # Ring semantics keep the newest three (steps 2, 3, 4).
    assert [r["sanitized_detail"]["step"] for r in retained] == [2, 3, 4]
    sink.close()


def test_roi_report_aggregates_per_tool_and_namespace(tmp_path):
    reporter = ROIReporter()
    base_ts = NOW
    for i in range(3):
        reporter.record(
            InvocationRecord(
                tool_id="ast_tool_a",
                namespace="ns_x",
                task_id=f"task-{i}",
                user_id="user-42",
                success=(i < 2),  # 2 of 3 succeed
                tokens_saved=100,
                timestamp=base_ts + timedelta(minutes=i),
            )
        )
    reporter.record(
        InvocationRecord(
            tool_id="ast_tool_b",
            namespace="ns_x",
            task_id="task-x",
            user_id="user-42",
            success=True,
            tokens_saved=50,
            timestamp=base_ts + timedelta(minutes=10),
        )
    )
    report = reporter.report(base_ts - timedelta(hours=1), base_ts + timedelta(hours=1))
    tool_a = next(t for t in report.tools if t.tool_id == "ast_tool_a")
    assert tool_a.reuse_count == 3
    assert tool_a.success_rate == pytest.approx(2 / 3)
    assert tool_a.estimated_tokens_saved == 300
    ns = next(n for n in report.namespaces if n.namespace == "ns_x")
    assert ns.tool_count == 2
    assert ns.reuse_count == 4


# ---------------------------------------------------------------------------
# T6.6 — async review workbench
# ---------------------------------------------------------------------------


class InMemoryReviewStore:
    """Minimal in-memory ReviewStore for tests."""

    def __init__(self) -> None:
        self._events: dict[str, ReviewEvent] = {}

    def upsert_review_event(self, event: ReviewEvent) -> None:
        self._events[event.event_id] = event

    def get_review_event(self, event_id: str) -> ReviewEvent | None:
        return self._events.get(event_id)

    def list_review_events(self, status=None, event_type=None):
        events = list(self._events.values())
        if status is not None:
            events = [e for e in events if e.status == status]
        if event_type is not None:
            events = [e for e in events if e.event_type == event_type]
        return events


def make_workbench():
    rbac = RoleBasedAccessControl()
    rbac.register_user("maintainer-1", UserRole.MAINTAINER, namespaces={"team_data"})
    rbac.register_user("member-1", UserRole.MEMBER, namespaces={"team_data"})
    store = InMemoryReviewStore()
    sent: list[dict] = []
    webhook = WebhookCardAdapter(sent.append)
    wb = ReviewWorkbench(store, rbac, notifiers=[webhook])
    return wb, store, rbac, sent


def test_publish_enqueues_cli_and_webhook():
    wb, store, _, sent = make_workbench()
    event = wb.publish(
        ReviewEventType.NEW_TOOL_LABELS_PENDING,
        reviewer_id="maintainer-1",
        tool_id="ast_tool_a",
        namespace="team_data",
        detail={"name": "new_tool"},
    )
    assert event.status == "open"
    assert any(e.event_id == event.event_id for e in wb.cli_queue.queue)
    assert any(card["event_id"] == event.event_id for card in sent)
    assert any(e.event_id == event.event_id for e in wb.todo_queue())


def test_publish_requires_reviewer():
    wb, _, _, _ = make_workbench()
    with pytest.raises(PrecipitationError):
        wb.publish(ReviewEventType.BREAKER_ALERT, reviewer_id="", tool_id="ast_x")


def test_callback_denied_for_non_maintainer():
    wb, store, _, _ = make_workbench()
    event = wb.publish(ReviewEventType.MERGE_CANDIDATE_CONFIRM, reviewer_id="maintainer-1", tool_id="ast_a")
    result = wb.apply_callback("member-1", event.event_id, ReviewAction.CONFIRM_MERGE)
    assert result.applied is False
    assert "Maintainer" in (result.reason or "")
    assert store.get_review_event(event.event_id).status == "open"  # unchanged


def test_callback_maintainer_add_labels_confirms():
    wb, store, _, _ = make_workbench()
    event = wb.publish(
        ReviewEventType.NEW_TOOL_LABELS_PENDING,
        reviewer_id="maintainer-1",
        tool_id="ast_a",
        detail={"labels": ["csv"]},
    )
    result = wb.apply_callback(
        "maintainer-1", event.event_id, ReviewAction.ADD_LABELS, payload={"labels": ["stats"]}
    )
    assert result.applied is True
    assert result.new_status == "confirmed"
    updated = store.get_review_event(event.event_id)
    assert updated.status == "confirmed"
    assert set(updated.detail["labels"]) == {"csv", "stats"}


def test_callback_confirm_and_reject_merge():
    wb, store, _, _ = make_workbench()
    ev_confirm = wb.publish(ReviewEventType.MERGE_CANDIDATE_CONFIRM, reviewer_id="maintainer-1", tool_id="ast_a")
    ev_reject = wb.publish(ReviewEventType.MERGE_CANDIDATE_CONFIRM, reviewer_id="maintainer-1", tool_id="ast_b")
    assert wb.apply_callback("maintainer-1", ev_confirm.event_id, ReviewAction.CONFIRM_MERGE).new_status == "confirmed"
    assert wb.apply_callback("maintainer-1", ev_reject.event_id, ReviewAction.REJECT_MERGE).new_status == "rejected"


def test_callback_unknown_event_is_reported_not_raised():
    wb, _, _, _ = make_workbench()
    result = wb.apply_callback("maintainer-1", "rev_missing", ReviewAction.CONFIRM_MERGE)
    assert result.applied is False
    assert result.reason == "unknown event"


def test_callback_on_resolved_event_is_stale():
    wb, store, _, _ = make_workbench()
    event = wb.publish(ReviewEventType.BREAKER_ALERT, reviewer_id="maintainer-1", tool_id="ast_a")
    wb.apply_callback("maintainer-1", event.event_id, ReviewAction.DENY_REVERT)
    second = wb.apply_callback("maintainer-1", event.event_id, ReviewAction.DENY_REVERT)
    assert second.applied is False
    assert "already" in (second.reason or "")


def test_converge_stale_converges_old_open_events():
    wb, store, _, _ = make_workbench()
    now = NOW
    old = ReviewEvent(
        event_id="rev_old0000001",
        event_type=ReviewEventType.REDACT_REVERT_REQUEST,
        tool_id="ast_old",
        namespace="team_data",
        detail={},
        status="open",
        created_at=now - timedelta(days=10),
    )
    fresh = ReviewEvent(
        event_id="rev_fresh000001",
        event_type=ReviewEventType.REDACT_REVERT_REQUEST,
        tool_id="ast_fresh",
        namespace="team_data",
        detail={},
        status="open",
        created_at=now - timedelta(days=1),
    )
    store.upsert_review_event(old)
    store.upsert_review_event(fresh)
    converged = wb.converge_stale(now=now)
    assert "rev_old0000001" in converged
    assert "rev_fresh000001" not in converged
    assert store.get_review_event("rev_old0000001").status == "converged"
    assert store.get_review_event("rev_fresh000001").status == "open"


def test_converge_stale_invokes_asset_updater_for_label_events():
    wb, store, _, _ = make_workbench()
    now = NOW
    old = ReviewEvent(
        event_id="rev_label000001",
        event_type=ReviewEventType.NEW_TOOL_LABELS_PENDING,
        tool_id="ast_needlabel",
        namespace="team_data",
        detail={},
        status="open",
        created_at=now - timedelta(days=30),
    )
    store.upsert_review_event(old)
    calls: list[tuple[str, object]] = []
    wb.converge_stale(now=now, asset_updater=lambda tool_id, asset: calls.append((tool_id, asset)))
    assert calls == [("ast_needlabel", None)]


def test_workbench_config_rejects_nonpositive_window():
    with pytest.raises(PrecipitationError):
        WorkbenchConfig(converge_after_days=0)


def test_cli_queue_notifier_is_always_present():
    rbac = RoleBasedAccessControl()
    wb = ReviewWorkbench(InMemoryReviewStore(), rbac)
    assert isinstance(wb.cli_queue, CLIQueueNotifier)
