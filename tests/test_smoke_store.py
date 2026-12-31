"""T7.3 feed acceptance: persistent latest-smoke-report store.

Covers the smoke-report seam end to end:

1. ``SqliteSmokeReportStore`` record/get/all_latest round-trips, replaces the
   prior result per ``tool_id``, and survives reopening a file-backed store;
2. ``SanitizationGate.run_sandbox_smoke`` records the real verdict into an
   injected store, never records the synthetic cache-miss result, and surfaces
   a broken store through ``last_smoke_store_error`` without changing the
   smoke verdict;
3. ``LiveDataSource.get_smoke_reports`` serves the store map to the lineage
   page (``{}`` when no store is wired).
"""

from __future__ import annotations

from core.interfaces import ISmokeReportStore, utcnow
from core.models import (
    ArtifactRef,
    AuditMeta,
    EventContext,
    EventPriority,
    ExecutionStatus,
    PrecipitationEvent,
    Protocol,
    RawPayload,
    SmokeTestResult,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolRuntime,
    ToolStatus,
)
from dashboard.api import LiveDataSource
from registry.smoke_store import SqliteSmokeReportStore
from sanitizer.gate import SanitizationGate

CLEAN_CODE = """
def add(a: int, b: int) -> int:
    return a + b
"""


def make_result(passed: bool = True) -> SmokeTestResult:
    """One representative smoke verdict."""
    return SmokeTestResult(
        passed=passed,
        status_after=ToolStatus.VERIFIED if passed else ToolStatus.DRAFT,
        exit_code=0 if passed else 1,
        duration_ms=12.5,
    )


def make_event(code: str = CLEAN_CODE) -> PrecipitationEvent:
    """One precipitation event around a raw payload."""
    return PrecipitationEvent(
        event_id="evt_smoke_store",
        timestamp=utcnow(),
        priority=EventPriority.LOW,
        context=EventContext(
            task_id="task_1", user_id="u_1", namespace_hint="team_test/proj_store"
        ),
        raw_payload=RawPayload(
            protocol=Protocol.NATIVE_PYTHON,
            tool_name="add_tool",
            code_or_config=code,
            execution_status=ExecutionStatus.SUCCESS,
        ),
    )


# ---------------------------------------------------------------------------
# 1) store round-trips
# ---------------------------------------------------------------------------


def test_record_get_roundtrip_and_overwrite():
    store = SqliteSmokeReportStore()
    assert store.get("ast_missing") is None
    store.record("ast_a", make_result(passed=True))
    assert store.get("ast_a").passed is True
    store.record("ast_a", make_result(passed=False))
    latest = store.get("ast_a")
    assert latest.passed is False
    assert latest.status_after is ToolStatus.DRAFT


def test_all_latest_returns_every_tool():
    store = SqliteSmokeReportStore()
    store.record("ast_a", make_result(passed=True))
    store.record("ast_b", make_result(passed=False))
    latest = store.all_latest()
    assert set(latest) == {"ast_a", "ast_b"}
    assert latest["ast_a"].passed is True
    assert latest["ast_b"].passed is False


def test_file_backed_store_survives_reopen(tmp_path):
    path = str(tmp_path / "smoke_reports.db")
    store = SqliteSmokeReportStore(path)
    store.record("ast_a", make_result(passed=True))
    store.close()

    reopened = SqliteSmokeReportStore(path)
    assert reopened.get("ast_a").passed is True
    reopened.close()


def test_store_is_an_ismoke_report_store():
    assert isinstance(SqliteSmokeReportStore(), ISmokeReportStore)


# ---------------------------------------------------------------------------
# 2) gate integration
# ---------------------------------------------------------------------------


def test_gate_records_real_smoke_verdict():
    store = SqliteSmokeReportStore()
    gate = SanitizationGate(smoke_report_store=store)
    sanitized = gate.normalize_and_sanitize(make_event())
    assert sanitized.normalized_asset is not None
    tool_id = sanitized.normalized_asset.tool_id

    smoke = gate.run_sandbox_smoke(sanitized.normalized_asset)
    stored = store.get(tool_id)
    assert stored is not None
    assert stored.passed == smoke.passed
    assert stored.status_after == smoke.status_after
    assert gate.last_smoke_store_error is None


def test_gate_does_not_record_cache_miss_result():
    store = SqliteSmokeReportStore()
    gate = SanitizationGate(smoke_report_store=store)
    # An asset that was never sanitized has no cached code: the synthetic
    # cache-miss result must not be persisted as a report.
    unknown = ToolAsset(
        tool_id="ast_unknown0000000000000000000009",
        namespace="team_test/proj_store",
        name="never_sanitized",
        version="0.1.0",
        owner_id="u_1",
        maintainer_group="team_test",
        classification=ToolClassification(
            domain="general", protocol=Protocol.NATIVE_PYTHON
        ),
        contract=ToolContract(
            summary="never sanitized",
            input_schema={"type": "object", "properties": {}},
            output_schema={"x-untyped": True},
        ),
        runtime=ToolRuntime(language="python"),
        artifact=ArtifactRef(
            artifact_uri="local://snapshots/ast_unknown/0.1.0", ast_sha256="0" * 64
        ),
        audit_meta=AuditMeta(created_at=utcnow(), updated_at=utcnow()),
    )
    result = gate.run_sandbox_smoke(unknown)
    assert result.passed is False
    assert store.all_latest() == {}


def test_broken_store_does_not_change_smoke_verdict():
    class BrokenStore(ISmokeReportStore):
        def record(self, tool_id: str, result: SmokeTestResult, version: str | None = None) -> None:
            raise OSError("disk on fire")

        def get(self, tool_id: str) -> SmokeTestResult | None:
            return None

        def all_latest(self) -> dict[str, SmokeTestResult]:
            return {}

    gate = SanitizationGate(smoke_report_store=BrokenStore())
    asset = gate.normalize_and_sanitize(make_event()).normalized_asset
    smoke = gate.run_sandbox_smoke(asset)
    assert smoke.passed is True  # verdict unchanged
    assert gate.last_smoke_store_error is not None
    assert "OSError" in gate.last_smoke_store_error


# ---------------------------------------------------------------------------
# 3) dashboard feed
# ---------------------------------------------------------------------------


class _StubAssetStore:
    def list_assets(self):
        return []


def test_live_data_source_serves_smoke_map():
    store = SqliteSmokeReportStore()
    store.record("ast_a", make_result(passed=True))
    source = LiveDataSource(_StubAssetStore(), smoke_store=store)
    reports = source.get_smoke_reports()
    assert set(reports) == {"ast_a"}
    assert reports["ast_a"].passed is True


def test_live_data_source_without_store_returns_empty():
    source = LiveDataSource(_StubAssetStore())
    assert source.get_smoke_reports() == {}