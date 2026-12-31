"""Full-system end-to-end integration test (Session 9 acceptance).

Chains every Phase 1–3 capability in one lifecycle, per
``integrations/docs/PHASE2_PHASE3_PROMPTS.md`` Session 9:

capture → sanitize/redact → static scan → three-level dedup → sandbox
smoke → hybrid retrieval injection → lazy mount execution → defect
circuit breaker → hash-chain audit verification → ROI statistics.

Each stage asserts the observable contract output, so a regression in any
link fails the whole chain loudly.
"""

from __future__ import annotations

from datetime import timedelta

from core.interfaces import utcnow
from core.models import (
    AuditActor,
    AuditTarget,
    DedupAction,
    EventContext,
    EventPriority,
    ExecutionStatus,
    InvocationRecord,
    MountRequest,
    MountStatus,
    PrecipitationEvent,
    PreflightRequest,
    Protocol,
    RawPayload,
    SanitizeStatus,
    ToolExecutionTrace,
    ToolStatus,
    UserRole,
)
from dedup.exact import ExactDeduplicator
from dedup.router import FunnelRouter
from governance.audit import AuditChain, AuditWriter, RingBufferSink, ROIReporter
from governance.circuit_breaker import ToolCircuitBreaker
from governance.health import StaticProbeSet
from governance.rbac import RoleBasedAccessControl
from injector.lazy_mounter import LazyMounter
from injector.preflight import PreflightInjector
from interceptor.hooks import InterceptorConfig, TraceInterceptor
from registry.asset_store import SqliteAssetStore
from registry.snapshot_store import LocalSnapshotStore
from sanitizer.gate import SanitizationGate

TOOL_CODE = (
    "def normalize_phone_cn(phone: str) -> str:\n"
    "    '''Normalize a mainland China mobile phone number.'''\n"
    "    digits = ''.join(ch for ch in phone if ch.isdigit())\n"
    "    return digits[-11:]\n"
)

INTENT = "normalize a mainland china mobile phone number"
NS = "team_demo/proj_demo"


def make_trace(task_id: str, invoke_count: int, code: str = TOOL_CODE) -> ToolExecutionTrace:
    return ToolExecutionTrace(
        task_id=task_id,
        user_id="alice",
        tool_name="normalize_phone_cn",
        protocol=Protocol.NATIVE_PYTHON,
        code_or_config=code,
        observed_inputs=[{"phone": "138-0000-0000"}],
        observed_outputs=[{"result": "13800000000"}],
        execution_status=ExecutionStatus.SUCCESS,
        execution_duration_ms=12,
        namespace_hint=NS,
        is_newly_generated=True,
        same_task_invoke_count=invoke_count,
    )


def make_raw_event(code: str, tool_name: str) -> PrecipitationEvent:
    return PrecipitationEvent(
        event_id="evt_e2e_direct",
        timestamp=utcnow(),
        priority=EventPriority.LOW,
        context=EventContext(task_id="task_direct", user_id="alice", namespace_hint=NS),
        raw_payload=RawPayload(
            protocol=Protocol.NATIVE_PYTHON,
            tool_name=tool_name,
            code_or_config=code,
            execution_status=ExecutionStatus.SUCCESS,
        ),
    )


def test_full_system_pipeline(tmp_path):
    """One tool travels the whole Phase 1–3 chain without breaking a link."""
    now = utcnow()

    # -- Stage 1: capture (interceptor accepts only after min invoke count) -----
    interceptor = TraceInterceptor(InterceptorConfig(wal_path=str(tmp_path / "wal.jsonl")))
    interceptor.on_tool_executed(make_trace("task_a", invoke_count=1))
    assert interceptor.rejection_count == 1  # below min invoke count → rejected
    interceptor.on_tool_executed(make_trace("task_a", invoke_count=2))
    events = interceptor.drain_for_processing(10)
    assert len(events) == 1
    assert interceptor.alerts == []

    gate = SanitizationGate()

    # -- Stage 2: sanitize + redact (Fail-Close gate) ---------------------------
    result = gate.normalize_and_sanitize(events[0])
    assert result.status is SanitizeStatus.PASS
    asset = result.normalized_asset
    assert asset is not None
    assert asset.namespace == NS

    # -- Stage 2b: redaction engine strips a hardcoded secret (T2.2) -----------
    leaky = gate.normalize_and_sanitize(
        make_raw_event(
            "def leaky():\n"
            "    api_key = 'sk-live-SECRETLEAK1234567890abc'\n"
            "    return api_key\n",
            "leaky_tool",
        )
    )
    assert len(leaky.replaced_secrets) >= 1  # the secret was redacted, not stored

    # -- Stage 3: isolated sandbox smoke verifies the clean asset (T2.4b) ------
    smoke = gate.run_sandbox_smoke(asset)
    assert smoke.passed is True
    assert smoke.status_after is ToolStatus.VERIFIED
    assert smoke.security_hit is False

    # -- Stage 4: three-level dedup funnel (exact short-circuits) --------------
    store = SqliteAssetStore()
    router = FunnelRouter(exact=ExactDeduplicator(store=store))
    first = router.evaluate(asset)
    assert first.action is DedupAction.ACTION_CREATE_NEW
    store.upsert_asset(asset)
    reuse = router.evaluate(asset.model_copy(deep=True))
    assert reuse.action is DedupAction.ACTION_REUSE_INC
    assert reuse.matched_tool_id == asset.tool_id

    # -- Stage 5: hybrid retrieval injection under budget (T4.x) ---------------
    rbac = RoleBasedAccessControl()
    rbac.register_user("bob", UserRole.MEMBER, namespaces={NS})
    health = StaticProbeSet({"registry": True, "snapshot": True})
    health.probe()
    injector = PreflightInjector(candidates=[asset], store=store, rbac=rbac, health=health)
    response = injector.retrieve_and_inject(
        PreflightRequest(
            task_id="task_b",
            user_id="bob",
            user_namespaces=[NS],
            prompt_intent=INTENT,
            top_k=3,
        )
    )
    assert response.degraded is False
    assert any(t.tool_id == asset.tool_id for t in response.injected_tools)

    # -- Stage 6: lazy mount materializes an isolated exec dir (T5.2) ----------
    snapshots = LocalSnapshotStore(tmp_path / "snapshots")
    snapshots.put_snapshot(asset.tool_id, asset.version, TOOL_CODE.encode())
    mounter = LazyMounter(store, snapshots)
    handle = mounter.mount_and_prepare(
        MountRequest(tool_id=asset.tool_id, user_id="alice")
    )
    assert handle.mount_status is MountStatus.MOUNTED
    assert handle.mount_ref["entrypoint"] == "tool.py"

    # -- Stage 7: defect circuit breaker quarantines after 3 distinct tasks ----
    breaker = ToolCircuitBreaker()
    for task_id in ("task_f1", "task_f2", "task_f3"):
        outcome = breaker.record_failure(
            asset.tool_id, asset.version, task_id, "ERR_TOOL_DEFECT_SYNTAX"
        )
    assert outcome.counted is True
    assert outcome.quarantined is True
    assert breaker.status_of(asset.tool_id, asset.version) is ToolStatus.QUARANTINED
    # A fixed version passing the smoke releases the quarantine.
    assert breaker.release_quarantine(asset.tool_id, asset.version, smoke) is True
    assert breaker.status_of(asset.tool_id, asset.version) is None

    # -- Stage 8: tamper-evident hash-chain audit (T6.2) -----------------------
    audit = AuditWriter(RingBufferSink(tmp_path / "audit.db", capacity=100), batch_size=10)
    actor = AuditActor(user_id="alice", role=UserRole.MEMBER, task_id="task_a")
    target = AuditTarget(tool_id=asset.tool_id, version=asset.version, namespace=NS)
    for event_type in ("TOOL_CAPTURED", "TOOL_SANITIZED", "DEDUP_DECISION", "TOOL_INJECTED"):
        audit.append(event_type, actor, target, {"stage": event_type}, timestamp=now)
    audit.flush(force=True)
    assert audit.verify_chain_integrity() is True
    records = audit.written_records()
    assert records[0]["prev_record_hash"] == "0" * 64
    tampered = [dict(r) for r in records]
    tampered[2]["sanitized_detail"] = {"stage": "FORGED"}
    assert AuditChain.verify_chain_integrity(tampered) is False

    # -- Stage 9: ROI statistics over invocations (T6.2) -----------------------
    roi = ROIReporter()
    for i in range(3):
        roi.record(
            InvocationRecord(
                tool_id=asset.tool_id,
                namespace=NS,
                task_id=f"task_roi_{i}",
                user_id="bob",
                success=(i < 2),
                tokens_saved=120,
                timestamp=now + timedelta(minutes=i),
            )
        )
    report = roi.report(now - timedelta(hours=1), now + timedelta(hours=1))
    tool_row = next(t for t in report.tools if t.tool_id == asset.tool_id)
    assert tool_row.reuse_count == 3
    assert tool_row.estimated_tokens_saved == 360
    ns_row = next(n for n in report.namespaces if n.namespace == NS)
    assert ns_row.reuse_count == 3

    interceptor.close()
