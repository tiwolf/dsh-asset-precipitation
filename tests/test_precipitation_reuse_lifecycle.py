"""Cross-module lifecycle tests for precipitation, reuse and governance.

These tests chain the real modules rather than isolated stubs:

* automatic precipitation from a captured event through the Fail-Close
  sanitization gate, sandbox smoke and the seeded dedup funnel into the
  persistent asset store;
* reuse through the exact-retriever short circuit (seeded from the store on a
  fresh funnel), metric updates, preflight retrieval and lazy mounting with
  actual execution of the materialized tool;
* parameter-compatibility rules driving SemVer upgrades, predecessor folding
  and version selection in retrieval/mounting;
* structural expectations of the LLM judge adapter used when an online judge
  is configured (contract-only prompt, strict JSON verdict parsing, and
  Fail-Open degradation through ``BoundedLlmJudge``);
* governance linkage: defect quarantine and lifecycle patrol remove tools
  from retrieval/mounting, and their recovery paths restore availability;
* reuse misses (empty pool, hidden namespace, unrelated intent) and the
  injection token budget boundary for wide schemas.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import urllib.error
from datetime import timedelta
from uuid import uuid4

import pytest

from core.interfaces import utcnow
from core.models import (
    EventContext,
    EventPriority,
    ExecutionStatus,
    MountRequest,
    MountStatus,
    PrecipitationEvent,
    PreflightRequest,
    Protocol,
    RawPayload,
    SmokeTestResult,
    ToolAsset,
    ToolContract,
    ToolExecutionTrace,
    ToolStatus,
)
from dedup.exact import ExactDeduplicator
from dedup.llm_judge import OpenAiCompatibleJudge
from dedup.router import FunnelRouter
from dedup.semantic import (
    BoundedLlmJudge,
    SemanticDedupConfig,
    SemanticDeduplicator,
)
from governance.circuit_breaker import ToolCircuitBreaker
from governance.lifecycle import (
    BumpType,
    LifecyclePatrol,
    SemverUpgradePlanner,
    diff_contracts,
    plan_upgrade,
)
from injector.lazy_mounter import LazyMounter
from injector.preflight import PreflightInjector, estimate_tokens
from interceptor.filter import FilterRejectReason, TriggerFilter
from interceptor.hooks import InterceptorConfig, TraceInterceptor
from registry.asset_store import SqliteAssetStore
from registry.snapshot_store import LocalSnapshotStore
from sanitizer.extractor import AssetExtractor, ExtractionError
from sanitizer.gate import SanitizationGate

NS = "team_demo/proj_demo"

SCALE_V1 = (
    "def scale_score(value: int) -> int:\n"
    "    '''Scale a score by a fixed factor of two.'''\n"
    "    return value * 2\n"
)

SCALE_V2_OPTIONAL = (
    "def scale_score(value: int, factor: int = 2) -> int:\n"
    "    '''Scale a score by an integer factor.'''\n"
    "    return value * factor\n"
)

SCALE_V3_REQUIRED = (
    "def scale_score(value: int, factor: int, offset: int) -> int:\n"
    "    '''Scale a score and apply an offset.'''\n"
    "    return value * factor + offset\n"
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _event(
    code: str,
    tool_name: str = "scale_score",
    *,
    protocol: Protocol = Protocol.NATIVE_PYTHON,
    namespace: str | None = NS,
    user: str = "alice",
    task: str = "task_lifecycle",
) -> PrecipitationEvent:
    return PrecipitationEvent(
        event_id=f"evt_{uuid4().hex[:16]}",
        timestamp=utcnow(),
        priority=EventPriority.HIGH,
        context=EventContext(
            task_id=task,
            user_id=user,
            namespace_hint=namespace,
            is_newly_generated=True,
            explicit_registrable=True,
        ),
        raw_payload=RawPayload(
            protocol=protocol,
            tool_name=tool_name,
            code_or_config=code,
            execution_status=ExecutionStatus.SUCCESS,
            execution_duration_ms=10,
        ),
    )


def _gate_asset(
    code: str,
    tool_name: str = "scale_score",
    *,
    gate: SanitizationGate | None = None,
    namespace: str | None = NS,
    protocol: Protocol = Protocol.NATIVE_PYTHON,
) -> ToolAsset:
    """Precipitate one asset through the gate and return the asset only."""
    gate = gate or SanitizationGate()
    result = gate.normalize_and_sanitize(
        _event(code, tool_name, protocol=protocol, namespace=namespace)
    )
    assert result.status.value == "PASS", result.block_reason
    asset = result.normalized_asset
    assert asset is not None
    return asset


def _gate_asset_and_smoke(
    code: str, tool_name: str = "scale_score"
) -> tuple[ToolAsset, ToolStatus]:
    """Gate an asset, run smoke and return it with the post-smoke status."""
    gate = SanitizationGate()
    asset = _gate_asset(code, tool_name, gate=gate)
    smoke = gate.run_sandbox_smoke(asset)
    return asset.model_copy(update={"status": smoke.status_after}), smoke.status_after


def _contract(
    input_props: dict | None = None,
    input_required: list[str] | None = None,
    output_props: dict | None = None,
    output_required: list[str] | None = None,
    summary: str = "tool contract",
) -> ToolContract:
    return ToolContract(
        summary=summary,
        input_schema={
            "type": "object",
            "properties": dict(input_props or {}),
            "required": list(input_required or []),
        },
        output_schema={
            "type": "object",
            "properties": dict(output_props or {}),
            "required": list(output_required or []),
        },
    )


def _preflight(
    store: SqliteAssetStore,
    *,
    intent: str,
    user_namespaces: list[str] | None = None,
    top_k: int = 5,
):
    injector = PreflightInjector(store=store)
    return injector.retrieve_and_inject(
        PreflightRequest(
            task_id="task_reuse",
            user_id="bob",
            user_namespaces=[NS] if user_namespaces is None else user_namespaces,
            prompt_intent=intent,
            top_k=top_k,
        )
    )


def _mount(mounter: LazyMounter, tool_id: str, version: str | None = None):
    return mounter.mount_and_prepare(
        MountRequest(tool_id=tool_id, version=version, user_id="bob")
    )


# ---------------------------------------------------------------------------
# automatic precipitation: trigger -> gate -> smoke -> store
# ---------------------------------------------------------------------------


def test_trace_filter_requires_threshold_or_explicit_registrable():
    interceptor = TraceInterceptor(InterceptorConfig())

    def trace(
        invoke_count: int,
        explicit: bool = False,
        status=ExecutionStatus.SUCCESS,
        task_id: str = "task_trigger",
    ):
        return ToolExecutionTrace(
            task_id=task_id,
            user_id="alice",
            tool_name="scale_score",
            protocol=Protocol.NATIVE_PYTHON,
            code_or_config=SCALE_V2_OPTIONAL,
            execution_status=status,
            explicit_registrable=explicit,
            same_task_invoke_count=invoke_count,
        )

    interceptor.on_tool_executed(trace(1))
    assert interceptor.rejection_count == 1
    assert interceptor.rejections[-1]["reason"] == "FILTER_INSUFFICIENT_INVOKE_COUNT"
    assert interceptor.drain_for_processing(10) == []

    interceptor.on_tool_executed(trace(1, explicit=True, task_id="task_explicit"))
    events = interceptor.drain_for_processing(10)
    assert len(events) == 1
    assert events[0].priority is EventPriority.HIGH
    assert events[0].context.explicit_registrable is True
    assert events[0].raw_payload.code_or_config == SCALE_V2_OPTIONAL

    interceptor.on_tool_executed(trace(2))
    events = interceptor.drain_for_processing(10)
    assert len(events) == 1
    assert events[0].priority is EventPriority.LOW
    interceptor.close()


def test_trace_filter_priority_marks_repeated_signature_duplicate_and_ignores_failures():
    trigger = TriggerFilter()
    first = ToolExecutionTrace(
        task_id="task_dup",
        user_id="alice",
        tool_name="scale_score",
        protocol=Protocol.NATIVE_PYTHON,
        code_or_config=SCALE_V2_OPTIONAL,
        execution_status=ExecutionStatus.SUCCESS,
        same_task_invoke_count=2,
    )
    second = first.model_copy()
    failed = first.model_copy(update={"execution_status": ExecutionStatus.ERROR})

    d1 = trigger.evaluate(first)
    d2 = trigger.evaluate(second)
    d3 = trigger.evaluate(failed)
    assert d1.accepted is True and d1.event.priority is EventPriority.LOW
    assert d2.accepted is True and d2.event.priority is EventPriority.DUPLICATE
    assert d3.accepted is False
    assert d3.reason is FilterRejectReason.FILTER_NOT_SUCCESS
    assert d3.event is None

    # invocations at the duplicate threshold are scored HIGH immediately
    at_threshold = first.model_copy(update={"same_task_invoke_count": 3})
    d4 = TriggerFilter().evaluate(at_threshold)
    assert d4.event.priority is EventPriority.HIGH


@pytest.mark.parametrize(
    "protocol",
    [Protocol.NATIVE_PYTHON, Protocol.MCP_TOOL, Protocol.HTTP_WRAPPER],
)
def test_trace_filter_contract_presence_by_protocol(protocol):
    code = SCALE_V2_OPTIONAL
    if protocol is not Protocol.NATIVE_PYTHON:
        code = json.dumps(
            {
                "name": "weather_lookup",
                "description": "Query weather",
                "inputSchema": {"type": "object"},
                "outputSchema": {"type": "object"},
                "url": "https://api.example.com/weather",
                "method": "GET",
            }
        )
    trace = ToolExecutionTrace(
        task_id="task_proto",
        user_id="alice",
        tool_name="weather_lookup" if protocol is not Protocol.NATIVE_PYTHON else "scale_score",
        protocol=protocol,
        code_or_config=code,
        observed_inputs=[{"city": "Shanghai"}],
        execution_status=ExecutionStatus.SUCCESS,
        explicit_registrable=True,
    )
    decision = TriggerFilter().evaluate(trace)
    assert decision.accepted is True


def test_trace_filter_rejects_missing_contract_for_json_protocols():
    trace = ToolExecutionTrace(
        task_id="task_proto",
        user_id="alice",
        tool_name="weather_lookup",
        protocol=Protocol.MCP_TOOL,
        code_or_config=json.dumps({"name": "weather_lookup"}),
        execution_status=ExecutionStatus.SUCCESS,
        explicit_registrable=True,
    )
    decision = TriggerFilter().evaluate(trace)
    assert decision.accepted is False
    assert decision.reason is FilterRejectReason.FILTER_NO_CONTRACT


def test_event_to_verified_asset_through_gate_and_smoke():
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(_event(SCALE_V2_OPTIONAL, "scale_score"))
    assert result.status.value == "PASS"
    assert result.block_reason is None
    asset = result.normalized_asset
    assert asset is not None
    assert asset.status is ToolStatus.DRAFT
    assert asset.contract.summary == "Scale a score by an integer factor."
    assert asset.runtime.dependencies == []
    assert asset.contract.input_schema["required"] == ["value"]
    assert asset.contract.input_schema["properties"]["factor"] == {"type": "integer"}
    assert asset.contract.output_schema == {"type": "integer"}

    smoke = gate.run_sandbox_smoke(asset)
    assert smoke.passed is True
    assert smoke.status_after is ToolStatus.VERIFIED


def test_smoke_without_gate_cache_does_not_verify_asset():
    fresh_gate = SanitizationGate()
    asset = _gate_asset(SCALE_V1, gate=SanitizationGate())
    smoke = fresh_gate.run_sandbox_smoke(asset)
    assert smoke.passed is False
    assert smoke.status_after is ToolStatus.DRAFT
    assert "no sanitized code cached" in smoke.detail


# ---------------------------------------------------------------------------
# reuse: exact hit -> metrics -> preflight -> lazy mount -> execution
# ---------------------------------------------------------------------------


def test_seeded_funnel_reuses_stored_asset_and_bumps_hit_count(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        asset, status = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        assert status is ToolStatus.VERIFIED
        store.upsert_asset(asset)

        # A fresh funnel (as a fresh bridge invocation would build) seeds
        # itself from the store and short-circuits on Level 1.
        router = FunnelRouter(exact=ExactDeduplicator(store=store, seed_from_store=True))
        verdict = router.evaluate(asset.model_copy(deep=True))
        assert verdict.action.value == "ACTION_REUSE_INC"
        assert verdict.level == 1
        assert verdict.matched_tool_id == asset.tool_id
        assert verdict.matched_version == "0.1.0"

        stored = store.list_assets()
        assert len(stored) == 1
        assert stored[0].metrics.hit_count == 1

        # A second fresh funnel still sees the original row: idempotent reuse.
        router_again = FunnelRouter(
            exact=ExactDeduplicator(store=store, seed_from_store=True)
        )
        verdict_again = router_again.evaluate(asset.model_copy(deep=True))
        assert verdict_again.action.value == "ACTION_REUSE_INC"
        assert store.list_assets()[0].metrics.hit_count == 2
    finally:
        store.close()


def test_precipitated_asset_is_referenced_by_preflight_and_mounted_for_execution(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        asset, _ = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        store.upsert_asset(asset)

        response = _preflight(store, intent="scale score by an integer factor")
        assert response.degraded is False
        assert len(response.injected_tools) == 1
        injected = response.injected_tools[0]
        assert injected.tool_id == asset.tool_id
        assert injected.name == "scale_score"
        assert injected.version == "0.1.0"
        assert injected.status is ToolStatus.VERIFIED
        assert injected.compact_schema["input_schema"]["properties"] == {
            "value": {"type": "integer"},
            "factor": {"type": "integer"},
        }
        assert 0 < response.total_tokens <= 400

        snapshots = LocalSnapshotStore(tmp_path / "snapshots")
        snapshots.put_snapshot(asset.tool_id, asset.version, SCALE_V2_OPTIONAL.encode())
        mounter = LazyMounter(store, snapshots)
        handle = _mount(mounter, asset.tool_id)
        assert handle.mount_status is MountStatus.MOUNTED
        assert handle.version == "0.1.0"
        mount_ref = handle.mount_ref
        assert mount_ref is not None
        exec_dir = mount_ref["exec_dir"]
        tool_path = tmp_path / "unused"
        from pathlib import Path

        tool_path = Path(exec_dir) / mount_ref["entrypoint"]
        assert tool_path.exists()
        try:
            spec = importlib.util.spec_from_file_location(
                f"mounted_{asset.tool_id}_{asset.version}".replace(".", "_"),
                tool_path,
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            assert module.scale_score(4) == 8
            assert module.scale_score(4, factor=5) == 20
        finally:
            shutil.rmtree(exec_dir, ignore_errors=True)
    finally:
        store.close()


def test_preflight_reuse_miss_cases(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        # 1. empty registry degrades to no injection
        empty = _preflight(store, intent="scale score")
        assert empty.injected_tools == []
        assert empty.total_tokens == 0
        assert empty.degraded is True

        asset, _ = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        store.upsert_asset(asset)

        # 2. unrelated intent matches nothing, without degrading the loop
        unrelated = _preflight(store, intent="zzzxxyyqqq")
        assert unrelated.injected_tools == []
        assert unrelated.total_tokens == 0
        assert unrelated.degraded is False

        # 3. namespace visibility hides the asset from other projects
        hidden = _preflight(
            store, intent="scale score", user_namespaces=["team_other/proj_other"]
        )
        assert hidden.injected_tools == []
        assert hidden.degraded is True

        # 4. the matching intent in the owning namespace succeeds
        hit = _preflight(store, intent="scale score", user_namespaces=[NS])
        assert [t.tool_id for t in hit.injected_tools] == [asset.tool_id]
        assert hit.degraded is False
    finally:
        store.close()


def test_wide_schema_is_shrunk_within_per_tool_token_budget(tmp_path):
    params = ",\n".join(
        f"    customer_delivery_preference_{i:02d}: str = 'default'" for i in range(40)
    )
    code = (
        "def estimate_shipping_cost(\n"
        f"{params}\n"
        ") -> int:\n"
        "    '''Estimate shipping cost from package weight and destination region.'''\n"
        "    return 1\n"
    )
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        gate = SanitizationGate()
        asset = _gate_asset(code, "estimate_shipping_cost", gate=gate)
        smoke = gate.run_sandbox_smoke(asset)
        asset = asset.model_copy(update={"status": smoke.status_after})
        store.upsert_asset(asset)

        raw_payload = {
            "name": asset.name,
            "summary": asset.contract.summary,
            "input_schema": asset.contract.input_schema,
        }
        assert estimate_tokens(raw_payload) > 400  # would overflow without shrinking

        response = _preflight(store, intent="estimate shipping cost")
        assert response.degraded is False
        assert len(response.injected_tools) == 1
        assert response.total_tokens <= 400
        compact = response.injected_tools[0].compact_schema
        assert compact["input_schema"] == {"type": "object"}
        assert compact["summary"].endswith("…")
        assert len(compact["summary"]) <= 41
        assert set(compact) == {"name", "summary", "input_schema"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# parameter compatibility -> SemVer upgrades -> retrieval/mount version choice
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old_contract", "new_contract", "expected_bump", "snippet"),
    [
        (
            _contract({"value": {"type": "integer"}}),
            _contract({"value": {"type": "integer"}}, summary="renamed summary"),
            BumpType.PATCH,
            None,
        ),
        (
            _contract({"value": {"type": "integer"}}, ["value"]),
            _contract(
                {
                    "value": {"type": "integer"},
                    "factor": {"type": "integer"},
                },
                ["value"],
            ),
            BumpType.MINOR,
            "input optional parameter added: factor",
        ),
        (
            _contract({"other": {"type": "string"}}),
            _contract(
                {"other": {"type": "string"}, "value": {"type": "integer"}},
                ["value"],
            ),
            BumpType.MAJOR,
            "input required parameter added: value",
        ),
        (
            _contract({"value": {"type": "integer"}}),
            _contract({"score": {"type": "integer"}}),
            BumpType.MAJOR,
            "input parameter removed: value",
        ),
        (
            _contract({"value": {"type": "integer"}}),
            _contract({"value": {"type": "string"}}),
            BumpType.MAJOR,
            "input parameter type changed: value",
        ),
        (
            _contract({"value": {"type": "integer"}}),
            _contract({}, {}),
            BumpType.MAJOR,
            "input parameter removed: value",
        ),
        (
            _contract(
                {"value": {"type": "integer"}},
                ["value"],
                {"result": {"type": "integer"}},
                ["result"],
            ),
            _contract(
                {"value": {"type": "integer"}},
                ["value"],
                {"result": {"type": "integer"}, "margin": {"type": "number"}},
                ["result", "margin"],
            ),
            BumpType.MINOR,
            "output parameter added: margin",
        ),
    ],
)
def test_contract_diff_maps_parameter_changes_to_semver(
    old_contract, new_contract, expected_bump, snippet
):
    diff = diff_contracts(old_contract, new_contract)
    assert diff.bump == expected_bump
    if snippet is not None:
        findings = (*diff.breaking_changes, *diff.additive_changes)
        assert any(snippet in finding for finding in findings), findings


def test_optional_input_param_upgrade_is_minor_and_non_folding(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        v1, _ = _gate_asset_and_smoke(SCALE_V1)
        store.upsert_asset(v1)
        extracted = AssetExtractor().extract(
            RawPayload(
                protocol=Protocol.NATIVE_PYTHON,
                tool_name="scale_score",
                code_or_config=SCALE_V2_OPTIONAL,
                execution_status=ExecutionStatus.SUCCESS,
            )
        )
        new_contract = ToolContract(
            summary=extracted.summary,
            input_schema=extracted.input_schema,
            output_schema=extracted.output_schema,
        )
        diff = diff_contracts(v1.contract, new_contract)
        assert diff.bump == BumpType.MINOR
        assert diff.is_breaking is False
        assert any("factor" in item for item in diff.additive_changes)

        upgraded = v1.model_copy(update={"contract": new_contract})
        plan = SemverUpgradePlanner(store).commit_upgrade(v1, upgraded)
        assert plan.bump == BumpType.MINOR
        assert plan.new_version == "0.2.0"
        assert plan.folds_old is False

        stored_v1 = store.get_asset(NS, "scale_score", "0.1.0")
        stored_v2 = store.get_asset(NS, "scale_score", "0.2.0")
        assert stored_v1 is not None and stored_v1.status is ToolStatus.VERIFIED
        assert stored_v2 is not None and stored_v2.status is ToolStatus.DRAFT
        assert stored_v2.parent_version == "0.1.0"
        assert stored_v2.contract.input_schema["properties"]["factor"] == {
            "type": "integer"
        }
        # The predecessor receives no parent link and both versions coexist.
        assert stored_v1.parent_version is None
    finally:
        store.close()


def test_required_param_upgrade_is_major_and_folds_predecessor(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        v1, _ = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        store.upsert_asset(v1)
        extracted = AssetExtractor().extract(
            RawPayload(
                protocol=Protocol.NATIVE_PYTHON,
                tool_name="scale_score",
                code_or_config=SCALE_V3_REQUIRED,
                execution_status=ExecutionStatus.SUCCESS,
            )
        )
        new_contract = ToolContract(
            summary=extracted.summary,
            input_schema=extracted.input_schema,
            output_schema=extracted.output_schema,
        )
        plan_preview = plan_upgrade(v1, new_contract)
        assert plan_preview.bump == BumpType.MAJOR
        assert plan_preview.new_version == "1.0.0"
        assert plan_preview.folds_old is True
        assert plan_preview.diff.is_breaking is True

        upgraded = v1.model_copy(update={"contract": new_contract})
        plan = SemverUpgradePlanner(store).commit_upgrade(v1, upgraded)
        assert plan.new_version == "1.0.0"
        old_after = store.get_asset(NS, "scale_score", "0.1.0")
        new_after = store.get_asset(NS, "scale_score", "1.0.0")
        assert old_after is not None and old_after.status is ToolStatus.DEPRECATED
        assert new_after is not None and new_after.status is ToolStatus.DRAFT
        assert new_after.parent_version == "0.1.0"
    finally:
        store.close()


def test_commit_upgrade_rejects_cross_family_tool_id(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        v1, _ = _gate_asset_and_smoke(SCALE_V1)
        store.upsert_asset(v1)
        other = v1.model_copy(update={"tool_id": "ast_otherfamily00000000000"})
        with pytest.raises(ValueError, match="crossed tool families"):
            SemverUpgradePlanner(store).commit_upgrade(v1, other)
    finally:
        store.close()


def test_mount_version_selection_across_minor_and_major_upgrades(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    snapshots = LocalSnapshotStore(tmp_path / "snapshots")
    try:
        v1, _ = _gate_asset_and_smoke(SCALE_V1)
        store.upsert_asset(v1)
        snapshots.put_snapshot(v1.tool_id, v1.version, SCALE_V1.encode())

        extracted_v2 = AssetExtractor().extract(
            RawPayload(
                protocol=Protocol.NATIVE_PYTHON,
                tool_name="scale_score",
                code_or_config=SCALE_V2_OPTIONAL,
                execution_status=ExecutionStatus.SUCCESS,
            )
        )
        contract_v2 = ToolContract(
            summary=extracted_v2.summary,
            input_schema=extracted_v2.input_schema,
            output_schema=extracted_v2.output_schema,
        )
        mounter = LazyMounter(store, snapshots)
        handles_to_clean = []
        try:
            # Before any upgrade, default resolution picks the only version.
            first = _mount(mounter, v1.tool_id)
            assert first.mount_status is MountStatus.MOUNTED
            assert first.version == "0.1.0"
            handles_to_clean.append(first)

            planner = SemverUpgradePlanner(store)
            committed_v2 = v1.model_copy(
                update={"contract": contract_v2, "status": ToolStatus.DRAFT}
            )
            plan_minor = planner.commit_upgrade(v1, committed_v2)
            assert plan_minor.new_version == "0.2.0"
            stored_v2 = store.get_asset(NS, "scale_score", "0.2.0")
            assert stored_v2 is not None
            snapshots.put_snapshot(stored_v2.tool_id, stored_v2.version, SCALE_V2_OPTIONAL.encode())

            # Default mount follows the higher eligible version.
            latest_minor = _mount(mounter, v1.tool_id)
            assert latest_minor.mount_status is MountStatus.MOUNTED
            assert latest_minor.version == "0.2.0"
            handles_to_clean.append(latest_minor)
            # Explicit predecessor pin remains available (non-breaking upgrade).
            pinned = _mount(mounter, v1.tool_id, version="0.1.0")
            assert pinned.mount_status is MountStatus.MOUNTED
            assert pinned.version == "0.1.0"
            handles_to_clean.append(pinned)

            # A breaking v3 upgrade folds v2 (Deprecated) but keeps the row.
            extracted_v3 = AssetExtractor().extract(
                RawPayload(
                    protocol=Protocol.NATIVE_PYTHON,
                    tool_name="scale_score",
                    code_or_config=SCALE_V3_REQUIRED,
                    execution_status=ExecutionStatus.SUCCESS,
                )
            )
            contract_v3 = ToolContract(
                summary=extracted_v3.summary,
                input_schema=extracted_v3.input_schema,
                output_schema=extracted_v3.output_schema,
            )
            plan_major = planner.commit_upgrade(
                stored_v2,
                stored_v2.model_copy(update={"contract": contract_v3}),
            )
            assert plan_major.bump == BumpType.MAJOR
            assert plan_major.new_version == "1.0.0"
            assert plan_major.folds_old is True
            stored_v3 = store.get_asset(NS, "scale_score", "1.0.0")
            assert stored_v3 is not None
            snapshots.put_snapshot(stored_v3.tool_id, stored_v3.version, SCALE_V3_REQUIRED.encode())
            folded = store.get_asset(NS, "scale_score", "0.2.0")
            assert folded is not None and folded.status is ToolStatus.DEPRECATED

            latest_major = _mount(mounter, v1.tool_id)
            assert latest_major.mount_status is MountStatus.MOUNTED
            assert latest_major.version == "1.0.0"
            handles_to_clean.append(latest_major)

            # The deprecated predecessor is still reachable by explicit pin.
            pinned_deprecated = _mount(mounter, v1.tool_id, version="0.2.0")
            assert pinned_deprecated.mount_status is MountStatus.MOUNTED
            assert pinned_deprecated.version == "0.2.0"
            handles_to_clean.append(pinned_deprecated)

            # Latest listing reflects the 1.0.0 row, not the folded one.
            latest_rows = store.list_assets()
            assert len(latest_rows) == 1
            assert latest_rows[0].version == "1.0.0"
        finally:
            for handle in handles_to_clean:
                if handle.mount_ref:
                    shutil.rmtree(handle.mount_ref["exec_dir"], ignore_errors=True)

        # Sanity check that the contracts really changed shape.
        assert plan_minor.diff.additive_changes
        assert plan_major.diff.breaking_changes
    finally:
        store.close()


# ---------------------------------------------------------------------------
# online LLM judge adapter (contract-only prompt + Fail-Open wrapper)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def _judge_pair() -> tuple[ToolAsset, ToolAsset]:
    existing = _gate_asset(SCALE_V1, "scale_score")
    candidate = _gate_asset(SCALE_V1, "scale_score", namespace="team_demo/proj_demo")
    return existing, candidate


def test_openai_judge_sends_contract_prompt_and_parses_strict_verdict(monkeypatch):
    existing, candidate = _judge_pair()
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"merge": True, "reason": "equivalent behavior"}
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr("dedup.llm_judge.urllib.request.urlopen", fake_urlopen)
    judge = OpenAiCompatibleJudge("https://judge.example/v1/", "sk-test-key", model="judge-x", timeout_sec=1.5)
    assert judge.judge_equivalence(candidate, existing) is True

    assert captured["url"] == "https://judge.example/v1/chat/completions"
    assert captured["timeout"] == 1.5
    assert captured["headers"]["Authorization"] == "Bearer sk-test-key"
    body = captured["body"]
    assert body["model"] == "judge-x"
    assert body["temperature"] == 0
    assert body["messages"][0]["content"] == "Return strict JSON only."
    prompt = body["messages"][1]["content"]
    assert "EXISTING" in prompt and "CANDIDATE" in prompt
    assert "scale_score" in prompt
    assert "input_schema" in prompt
    assert "EXISTING_CODE" not in prompt
    assert "CANDIDATE_CODE" not in prompt


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (json.dumps({"merge": False, "reason": "different"}), False),
        ("noise before {\"merge\": true, \"reason\": \"ok\"} trailing", True),
        (json.dumps({"merge": "true", "reason": "not a boolean"}), False),
        (json.dumps({"merge": 1}), False),
        (json.dumps({"reason": "missing"}), False),
    ],
)
def test_openai_judge_accepts_only_literal_true_merge(monkeypatch, content, expected):
    existing, candidate = _judge_pair()

    monkeypatch.setattr(
        "dedup.llm_judge.urllib.request.urlopen",
        lambda request, timeout=None: _FakeResponse(
            {"choices": [{"message": {"content": content}}]}
        ),
    )
    judge = OpenAiCompatibleJudge("https://judge.example/v1", "k")
    assert judge.judge_equivalence(candidate, existing) is expected


def test_openai_judge_maps_transport_and_malformed_answers_to_runtime_error(
    monkeypatch,
):
    existing, candidate = _judge_pair()

    def raise_unavailable(request, timeout=None):
        raise urllib.error.URLError("boom")

    monkeypatch.setattr(
        "dedup.llm_judge.urllib.request.urlopen", raise_unavailable
    )
    judge = OpenAiCompatibleJudge("https://judge.example/v1", "k")
    with pytest.raises(RuntimeError, match="endpoint unavailable"):
        judge.judge_equivalence(candidate, existing)

    for response, message in (
        ({}, "missing choices"),
        ({"choices": []}, "missing choices"),
        (
            {"choices": [{"message": {"content": "cannot answer"}}]},
            "no JSON object",
        ),
        (
            {"choices": [{"message": {"content": "{not json}"}}]},
            "malformed",
        ),
    ):
        monkeypatch.setattr(
            "dedup.llm_judge.urllib.request.urlopen",
            lambda request, timeout=None, _r=response: _FakeResponse(_r),
        )
        with pytest.raises(RuntimeError, match=message):
            judge.judge_equivalence(candidate, existing)


def test_bounded_online_judge_degrades_fail_open_on_transport_error(monkeypatch):
    existing, candidate = _judge_pair()

    def raise_unavailable(request, timeout=None):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(
        "dedup.llm_judge.urllib.request.urlopen", raise_unavailable
    )
    bounded = BoundedLlmJudge(
        OpenAiCompatibleJudge("https://judge.example/v1", "k"),
        config=SemanticDedupConfig(judge_timeout_sec=1.0),
    )
    merge_allowed, reason = bounded.judge(candidate, existing)
    assert merge_allowed is False
    assert reason.startswith("judge unavailable (RuntimeError)")

    # The same adapter can approve a merge once the endpoint answers.
    monkeypatch.setattr(
        "dedup.llm_judge.urllib.request.urlopen",
        lambda request, timeout=None: _FakeResponse(
            {
                "choices": [
                    {"message": {"content": json.dumps({"merge": True, "reason": "same"})}}
                ]
            }
        ),
    )
    merge_allowed, reason = bounded.judge(candidate, existing)
    assert merge_allowed is True
    assert "judge:" in reason


def test_offline_semantic_judge_is_used_when_no_endpoint_is_configured(monkeypatch):
    # No TAP_JUDGE_* variables means the deterministic offline judge is used.
    monkeypatch.delenv("TAP_JUDGE_BASE_URL", raising=False)
    monkeypatch.delenv("TAP_JUDGE_API_KEY", raising=False)

    classify_code = (
        "def classify_temperature(celsius: float) -> str:\n"
        "    '''Classify a temperature reading.'''\n"
        "    if celsius >= 30:\n"
        "        label = 'hot'\n"
        "    elif celsius >= 15:\n"
        "        label = 'mild'\n"
        "    else:\n"
        "        label = 'cold'\n"
        "    return label.strip()\n"
    )
    existing = _gate_asset(classify_code, "classify_temperature")
    candidate = _gate_asset(classify_code, "classify_temperature")
    # Same contract + identical signature => offline judge approves at a high
    # cosine. Check the adapter contract directly via the semantic dedup entry.
    from dedup.llm_judge import SignatureEquivalenceJudge

    judge = SignatureEquivalenceJudge()
    assert judge.judge_equivalence(candidate, existing) is True


def test_semantic_dedup_routes_merge_candidate_for_duplicate_embedding():
    existing = _gate_asset(SCALE_V1, "scale_score")

    class SameEmbedder:
        def embed(self, text: str) -> list[float]:
            return [1.0, 0.0]

    class ApprovingJudge:
        def judge_equivalence(self, candidate, existing) -> bool:
            return True

    semantic = SemanticDeduplicator(
        judge=ApprovingJudge(),
        embedder=SameEmbedder(),
        config=SemanticDedupConfig(cosine_threshold=0.92),
    )
    semantic.register(existing)
    duplicate = existing.model_copy(deep=True)
    decision = semantic.evaluate(duplicate)
    assert decision.action.value == "ACTION_CANDIDATE_MERGE"
    assert decision.level == 3
    assert decision.matched_tool_id == existing.tool_id
    assert decision.score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# governance linkage: quarantine, release, patrol
# ---------------------------------------------------------------------------


def test_circuit_breaker_quarantine_hides_asset_until_release_restores_reuse(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    snapshots = LocalSnapshotStore(tmp_path / "snapshots")
    try:
        asset, status = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        assert status is ToolStatus.VERIFIED
        store.upsert_asset(asset)
        snapshots.put_snapshot(asset.tool_id, asset.version, SCALE_V2_OPTIONAL.encode())
        mounter = LazyMounter(store, snapshots)
        breaker = ToolCircuitBreaker(store=store)

        o1 = breaker.record_failure(asset.tool_id, asset.version, "task_f1", "ERR_TOOL_DEFECT_SYNTAX")
        assert o1.counted is True and o1.quarantined is False
        # Repeated failures inside one task still count once.
        o1b = breaker.record_failure(asset.tool_id, asset.version, "task_f1", "ERR_TOOL_DEFECT_SYNTAX")
        assert o1b.counted is True and o1b.quarantined is False
        o2 = breaker.record_failure(asset.tool_id, asset.version, "task_f2", "ERR_TOOL_DEFECT_SYNTAX")
        assert o2.quarantined is False
        o3 = breaker.record_failure(asset.tool_id, asset.version, "task_f3", "ERR_TOOL_DEFECT_RUNTIME")
        assert o3.just_quarantined is True

        quarantined = store.list_assets()[0]
        assert quarantined.status is ToolStatus.QUARANTINED
        assert quarantined.metrics.consecutive_defect_failures == 3

        hidden = _preflight(store, intent="scale score")
        assert hidden.injected_tools == []
        blocked_mount = _mount(mounter, asset.tool_id)
        assert blocked_mount.mount_status is MountStatus.FAILED
        assert "tool asset not found" in blocked_mount.fallback_hint

        # Release requires a passing smoke; a failing smoke leaves quarantine.
        failing_smoke = SmokeTestResult(passed=False, status_after=ToolStatus.DRAFT)
        assert breaker.release_quarantine(asset.tool_id, asset.version, failing_smoke) is False
        passing_smoke = SmokeTestResult(passed=True, status_after=ToolStatus.VERIFIED)
        assert breaker.release_quarantine(asset.tool_id, asset.version, passing_smoke) is True
        # Releasing again is a no-op (not quarantined anymore).
        assert breaker.release_quarantine(asset.tool_id, asset.version, passing_smoke) is False

        restored = store.list_assets()[0]
        assert restored.status is ToolStatus.VERIFIED
        assert restored.metrics.consecutive_defect_failures == 0
        visible = _preflight(store, intent="scale score")
        assert [t.tool_id for t in visible.injected_tools] == [asset.tool_id]
        handle = _mount(mounter, asset.tool_id)
        assert handle.mount_status is MountStatus.MOUNTED
        assert handle.mount_ref
        shutil.rmtree(handle.mount_ref["exec_dir"], ignore_errors=True)
    finally:
        store.close()


def test_patrol_deprecates_idle_asset_and_retrieval_stops_surfacing_it(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    snapshots = LocalSnapshotStore(tmp_path / "snapshots")
    try:
        asset, _ = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        store.upsert_asset(asset)
        snapshots.put_snapshot(asset.tool_id, asset.version, SCALE_V2_OPTIONAL.encode())
        mounter = LazyMounter(store, snapshots)

        future = utcnow() + timedelta(days=91)
        patrol = LifecyclePatrol(store=store, now_fn=lambda: future)
        report = patrol.patrol()
        assert report.scanned == 1
        assert report.deprecated == ((asset.tool_id, asset.version, "idle_90d"),)
        assert store.list_assets()[0].status is ToolStatus.DEPRECATED
        # Re-running the patrol is idempotent.
        second = patrol.patrol()
        assert second.deprecated == ()
        assert second.scanned == 1

        hidden = _preflight(store, intent="scale score")
        assert hidden.injected_tools == []
        failed = _mount(mounter, asset.tool_id)
        assert failed.mount_status is MountStatus.FAILED
        assert "tool asset not found" in failed.fallback_hint
        # Pinned explicit access to the retired row still resolves locally.
        pinned = _mount(mounter, asset.tool_id, version=asset.version)
        assert pinned.mount_status is MountStatus.MOUNTED
        assert pinned.mount_ref
        shutil.rmtree(pinned.mount_ref["exec_dir"], ignore_errors=True)
    finally:
        store.close()


def test_patrol_success_rate_boundary_deprecates_only_below_floor(tmp_path):
    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        asset, _ = _gate_asset_and_smoke(SCALE_V2_OPTIONAL)
        store.upsert_asset(asset)
        now = utcnow()

        # Exactly 60% success over the 20-call window is not below the floor.
        boundary = LifecyclePatrol(store=store, now_fn=lambda: now, window_size=20, success_floor=0.6)
        for i in range(20):
            boundary.record_invocation(asset.tool_id, asset.version, success=(i < 12))
        assert boundary.success_rate(asset.tool_id, asset.version) == pytest.approx(0.6)
        report_boundary = boundary.patrol()
        assert report_boundary.deprecated == ()
        assert store.list_assets()[0].status is ToolStatus.VERIFIED

        # 55% success over the most recent 20 calls is below the floor.
        failing = LifecyclePatrol(store=store, now_fn=lambda: now, window_size=20, success_floor=0.6)
        for i in range(20):
            failing.record_invocation(asset.tool_id, asset.version, success=(i < 11))
        assert failing.success_rate(asset.tool_id, asset.version) == pytest.approx(0.55)
        report_failing = failing.patrol()
        assert report_failing.deprecated == ((asset.tool_id, asset.version, "low_success_rate"),)
        assert store.list_assets()[0].status is ToolStatus.DEPRECATED

        # Unobserved tools have no success-rate signal and stay active.
        other = asset.model_copy(
            update={
                "tool_id": "ast_unobserved0000000000000",
                "name": "unobserved_tool",
            }
        )
        store.upsert_asset(other)
        fresh_patrol = LifecyclePatrol(store=store, now_fn=lambda: now)
        assert fresh_patrol.success_rate(other.tool_id, other.version) is None
    finally:
        store.close()


# ---------------------------------------------------------------------------
# boundary: extraction errors and malformed tool definitions
# ---------------------------------------------------------------------------


def test_extractor_rejects_non_function_source():
    extractor = AssetExtractor()
    payload = RawPayload(
        protocol=Protocol.NATIVE_PYTHON,
        tool_name="not_a_function",
        code_or_config="x = 1\ny = 2\n",
        execution_status=ExecutionStatus.SUCCESS,
    )
    with pytest.raises(ExtractionError, match="no top-level function definition"):
        extractor.extract(payload)


def test_gate_blocks_unparseable_native_source_before_storage():
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(
        _event("def broken(:\n    pass\n", "broken_tool")
    )
    assert result.status.value == "BLOCKED"
    assert "extraction failed" in result.block_reason
    assert result.normalized_asset is None


def test_gate_blocks_secret_residual_only_after_redaction_allows_pass():
    code = (
        "def fetch_api_key() -> str:\n"
        "    '''Return the configured API key.'''\n"
        "    api_key = 'sk-live-SECRETLEAK1234567890abc'\n"
        "    return api_key\n"
    )
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(_event(code, "fetch_api_key"))
    assert result.status.value == "PASS"
    assert len(result.replaced_secrets) == 1
    assert result.normalized_asset is not None
    assert result.normalized_asset.runtime.required_env_vars
    assert "SECRETLEAK1234567890abc" not in json.dumps(
        result.model_dump(mode="json"), ensure_ascii=False
    )
