"""Step-6 governance/review closure tests (audit fix plan §6)."""

from __future__ import annotations

from datetime import datetime, timezone

from core.models import (
    AuditMeta,
    Protocol,
    ReviewAction,
    ReviewEventType,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolRuntime,
    ToolStatus,
    UserRole,
    Visibility,
)
from governance.audit import AuditWriter, RingBufferSink
from governance.rbac import RoleBasedAccessControl
from governance.review_store import SqliteReviewStore
from governance.review_workbench import ReviewWorkbench
from registry.asset_store import SqliteAssetStore

NOW = datetime(2026, 12, 29, 3, 0, 0, tzinfo=timezone.utc)
SHA = "b" * 64


def make_asset(tool_id: str = "ast_step6_asset", owner_id: str = "owner-1") -> ToolAsset:
    return ToolAsset(
        tool_id=tool_id,
        namespace="team_data",
        name="clean_rows",
        version="1.0.0",
        status=ToolStatus.VERIFIED,
        visibility=Visibility.TEAM,
        owner_id=owner_id,
        maintainer_group="team_data",
        classification=ToolClassification(
            domain="data_processing",
            protocol=Protocol.NATIVE_PYTHON,
            tags=["csv"],
        ),
        contract=ToolContract(
            summary="Drop outliers from rows.",
            input_schema={"type": "object", "properties": {"rows": {"type": "array"}}, "required": ["rows"]},
            output_schema={"type": "array"},
        ),
        runtime=ToolRuntime(language="python", timeout_sec=30),
        artifact={"artifact_uri": f"local://snapshots/{tool_id}/1.0.0", "ast_sha256": SHA},
        audit_meta=AuditMeta(source_task_id="task-1", created_at=NOW, updated_at=NOW),
    )


def _env(tmp_path):
    rbac = RoleBasedAccessControl()
    rbac.register_user("owner-1", UserRole.MEMBER, namespaces={"team_data"})
    rbac.register_user("maintainer", UserRole.MAINTAINER, namespaces={"team_data"})
    assets = SqliteAssetStore(tmp_path / "registry.db")
    assets.upsert_asset(make_asset())
    reviews = SqliteReviewStore(tmp_path / "reviews.db")
    sink = RingBufferSink(tmp_path / "audit.db", capacity=100)
    writer = AuditWriter(sink, batch_size=1)
    wb = ReviewWorkbench(reviews, rbac, asset_store=assets, audit_writer=writer)
    return wb, reviews, assets, sink, rbac


def test_sqlite_review_store_persists_across_instances(tmp_path):
    wb, reviews, _, _, _ = _env(tmp_path)
    event = wb.publish(
        ReviewEventType.NEW_TOOL_LABELS_PENDING,
        reviewer_id="maintainer",
        tool_id="ast_step6_asset",
        namespace="team_data",
    )
    reopened = SqliteReviewStore(tmp_path / "reviews.db")
    loaded = reopened.get_review_event(event.event_id)
    assert loaded is not None and loaded.event_type is event.event_type
    assert any(e.event_id == event.event_id for e in reopened.list_review_events())


def test_owner_callback_applies_labels_to_asset_and_writes_audit(tmp_path):
    wb, reviews, assets, sink, _ = _env(tmp_path)
    event = wb.publish(
        ReviewEventType.NEW_TOOL_LABELS_PENDING,
        reviewer_id="maintainer",
        tool_id="ast_step6_asset",
        namespace="team_data",
        detail={"labels": ["needs-review"]},
    )
    result = wb.apply_callback(
        "owner-1",
        event.event_id,
        ReviewAction.ADD_LABELS,
        {"labels": ["csv-clean"]},
    )
    assert result.applied is True
    updated = assets.get_asset("team_data", "clean_rows", "1.0.0")
    assert "csv-clean" in updated.classification.tags
    assert reviews.get_review_event(event.event_id).status == "confirmed"
    records = sink.all_records()
    assert any(r.get("event_type") == "REVIEW_CALLBACK_APPLIED" for r in records)
    assert records[-1]["sanitized_detail"]["event_id"] == event.event_id


def test_non_owner_member_still_denied(tmp_path):
    wb, _, assets, sink, rbac = _env(tmp_path)
    rbac.register_user("bystander", UserRole.MEMBER, namespaces={"team_data"})
    event = wb.publish(
        ReviewEventType.NEW_TOOL_LABELS_PENDING,
        reviewer_id="maintainer",
        tool_id="ast_step6_asset",
        namespace="team_data",
    )
    result = wb.apply_callback("bystander", event.event_id, ReviewAction.ADD_LABELS, {"labels": ["x"]})
    assert result.applied is False
    assert "labels" not in assets.get_asset("team_data", "clean_rows", "1.0.0").classification.tags
    assert sink.all_records() == []


def test_notifier_failure_does_not_block_publish(tmp_path):
    wb, reviews, _, _, _ = _env(tmp_path)

    class Broken:
        def notify(self, event):
            raise RuntimeError("webhook down")

    wb._notifiers.append(Broken())
    event = wb.publish(
        ReviewEventType.BREAKER_ALERT,
        reviewer_id="maintainer",
        tool_id="ast_step6_asset",
        namespace="team_data",
    )
    assert reviews.get_review_event(event.event_id) is not None
    assert any("webhook down" in msg for msg in wb.notifier_errors)


def test_org_change_updates_asset_custody_and_demotes(tmp_path):
    rbac = RoleBasedAccessControl()
    rbac.register_user("owner-x", UserRole.MAINTAINER, namespaces={"team_data"})
    rbac.register_user("maint-2", UserRole.MAINTAINER, namespaces={"team_data"})
    asset = make_asset(owner_id="owner-x")
    report = rbac.sync_member_removed("owner-x", "team_data", [asset], maintainers={"maint-2"})
    assert report.updated_assets and report.updated_assets[0].owner_id == "team_data"
    record = rbac._user("owner-x")
    assert record is not None and record.role is UserRole.MEMBER
    assert "team_data" not in record.namespaces
