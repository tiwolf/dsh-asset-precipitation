"""Contract-model validation tests (Session 1, T0.1 deliverable).

Every test here pins a rule from ``integrations/docs/ARCHITECTURE_CONTRACTS.md``
so contract drift fails loud in CI instead of corrupting the pipeline.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from core.models import (
    GENESIS_HASH,
    PREFLIGHT_PER_TOOL_TOKEN_BUDGET,
    PREFLIGHT_TOTAL_TOKEN_BUDGET,
    AuditMeta,
    AuditRecord,
    AuditTarget,
    DedupAction,
    EventPriority,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolMetrics,
    ToolRuntime,
    ToolStatus,
    UserRole,
    Visibility,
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
            protocol="native_python",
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


def test_asset_round_trip():
    """A full asset survives JSON round-trip field-for-field."""
    asset = make_asset()
    restored = ToolAsset.model_validate_json(asset.model_dump_json())
    assert restored == asset
    assert restored.contract.input_schema["required"] == ["rows"]
    assert restored.metrics.hit_count == 0


def test_extra_fields_forbidden():
    """Unknown fields fail loud (strict models, contract drift guard)."""
    payload = make_asset().model_dump()
    payload["surprise_field"] = 1
    with pytest.raises(ValidationError):
        ToolAsset.model_validate(payload)


def test_bad_semver_rejected():
    """Version must be strict X.Y.Z semver."""
    with pytest.raises(ValidationError):
        make_asset(version="1.2")
    with pytest.raises(ValidationError):
        make_asset(version="v1.2.3")


def test_required_must_exist_in_properties():
    """JSON-schema ``required`` keys must appear in ``properties``."""
    with pytest.raises(ValidationError):
        ToolContract(
            summary="x",
            input_schema={"type": "object", "properties": {"a": {}}, "required": ["b"]},
            output_schema={"type": "object"},
        )


def test_bad_sha256_rejected():
    """ast_sha256 must be 64 lowercase hex characters."""
    with pytest.raises(ValidationError):
        make_asset(artifact={"artifact_uri": "local://x", "ast_sha256": "XYZ"})


def test_audit_record_hash_chain_shape():
    """Audit records validate the genesis-linked hash chain shape."""
    record = AuditRecord(
        audit_id="aud_0001",
        prev_record_hash=GENESIS_HASH,
        record_hash=SHA,
        timestamp=NOW,
        event_type="TOOL_ASSET_CREATED",
        actor={"user_id": "user-42", "role": UserRole.MEMBER, "task_id": "task-7"},
        target=AuditTarget(tool_id="ast_9f8e7d6c5b4a3f2e1d0c9b8a", version="1.2.0"),
        sanitized_detail={"params_digest": SHA},
    )
    assert record.prev_record_hash == GENESIS_HASH
    with pytest.raises(ValidationError):
        AuditRecord.model_validate({**record.model_dump(), "prev_record_hash": "not-a-hash"})


def test_event_priority_eviction_order():
    """Backpressure evicts LOW first, then DUPLICATE, HIGH last."""
    assert EventPriority.LOW.eviction_rank < EventPriority.DUPLICATE.eviction_rank
    assert EventPriority.DUPLICATE.eviction_rank < EventPriority.HIGH.eviction_rank


def test_dedup_action_duplicate_flags():
    """Reuse/upgrade/merge are duplicates; create-new is not."""
    assert DedupAction.ACTION_REUSE_INC.is_duplicate
    assert DedupAction.ACTION_UPGRADE_MINOR.is_duplicate
    assert DedupAction.ACTION_CANDIDATE_MERGE.is_duplicate
    assert not DedupAction.ACTION_CREATE_NEW.is_duplicate


def test_token_budget_constants():
    """Injection budgets match the GOAL.md red lines."""
    assert PREFLIGHT_TOTAL_TOKEN_BUDGET == 2000
    assert PREFLIGHT_PER_TOOL_TOKEN_BUDGET == 400


def test_metrics_defaults():
    """Fresh assets start with zeroed counters and no defect failures."""
    metrics = ToolMetrics()
    assert metrics.hit_count == 0
    assert metrics.consecutive_defect_failures == 0
    assert metrics.avg_latency_ms is None


def test_negative_metrics_rejected():
    """Counters cannot go negative (pydantic ge=0 constraints)."""
    with pytest.raises(ValidationError):
        ToolMetrics(hit_count=-1)


def test_dataset_samples_are_json():
    """Sanity: the committed dataset file parses as a JSON list."""
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "benchmarks" / "dataset_v1" / "samples.json"
    samples = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(samples, list)
    assert len(samples) == 100