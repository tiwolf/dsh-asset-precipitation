"""MVP end-to-end lifecycle test (Session 4 acceptance, PHASE1_PROMPTS.md).

Task A generates and invokes a tool twice → the interceptor captures it
asynchronously (WAL), the Fail-Close gate sanitizes it, dedup registers it,
and the registry stores it. Task B preflight-injects the compact schema
under budget. Task C invokes the same tool again → REUSE_INC with a bumped
hit_count and no duplicate asset. Finally a simulated storage outage must
degrade injection Fail-Open and spool the event without plaintext leaks.
"""

from __future__ import annotations

from benchmarks.baseline_stubs import build_tool_asset
from core.models import (
    DedupAction,
    ExecutionStatus,
    PreflightRequest,
    Protocol,
    SanitizeStatus,
    ToolExecutionTrace,
    UserRole,
)
from dedup.exact import ExactDeduplicator
from dedup.router import FunnelRouter
from governance.health import StaticProbeSet
from governance.rbac import RoleBasedAccessControl
from governance.spool import DegradedEventSpool
from injector.preflight import PreflightInjector
from interceptor.hooks import InterceptorConfig, TraceInterceptor
from registry.asset_store import SqliteAssetStore
from sanitizer.gate import SanitizationGate

TOOL_CODE = (
    "def normalize_phone_cn(phone):\n"
    "    '''Normalize a mainland China mobile phone number.'''\n"
    "    digits = ''.join(ch for ch in phone if ch.isdigit())\n"
    "    return digits[-11:]\n"
)

INTENT = "normalize a mainland china mobile phone number"


def make_trace(task_id: str, invoke_count: int) -> ToolExecutionTrace:
    """One observed successful execution of the demo tool."""
    return ToolExecutionTrace(
        task_id=task_id,
        user_id="alice",
        tool_name="normalize_phone_cn",
        protocol=Protocol.NATIVE_PYTHON,
        code_or_config=TOOL_CODE,
        observed_inputs=[{"phone": "138-0000-0000"}],
        observed_outputs=[{"result": "13800000000"}],
        execution_status=ExecutionStatus.SUCCESS,
        execution_duration_ms=12,
        namespace_hint="team_demo/proj_demo",
        is_newly_generated=True,
        same_task_invoke_count=invoke_count,
    )


def test_mvp_full_lifecycle(tmp_path):
    """Capture → sanitize → dedup → store → inject → dedup+1 → Fail-Open."""
    # -- Task A: two invocations, one accepted capture -------------------------
    interceptor = TraceInterceptor(
        InterceptorConfig(wal_path=str(tmp_path / "wal.jsonl"))
    )
    interceptor.on_tool_executed(make_trace("task_a", invoke_count=1))
    assert interceptor.rejection_count == 1  # below min invoke count
    interceptor.on_tool_executed(make_trace("task_a", invoke_count=2))
    events = interceptor.drain_for_processing(10)
    assert len(events) == 1
    assert interceptor.alerts == []  # Fail-Open never fired

    # -- Fail-Close gate produces the normalized asset --------------------------
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(events[0])
    assert result.status is SanitizeStatus.PASS
    asset = result.normalized_asset
    assert asset is not None
    assert asset.namespace == "team_demo/proj_demo"

    # -- Dedup registers it; the registry stores it ------------------------------
    store = SqliteAssetStore()
    router = FunnelRouter(exact=ExactDeduplicator(store=store))
    store.upsert_asset(asset)
    first = router.evaluate(asset)
    assert first.action is DedupAction.ACTION_CREATE_NEW

    # -- Task B: preflight injects the compact schema under budget ---------------
    rbac = RoleBasedAccessControl()
    rbac.register_user("bob", UserRole.MEMBER, namespaces={"team_demo/proj_demo"})
    health = StaticProbeSet({"registry": True, "snapshot": True})
    health.probe()
    injector = PreflightInjector(
        candidates=[asset], store=store, rbac=rbac, health=health
    )
    response = injector.retrieve_and_inject(
        PreflightRequest(
            task_id="task_b",
            user_id="bob",
            user_namespaces=["team_demo/proj_demo"],
            prompt_intent=INTENT,
            top_k=3,
        )
    )
    assert response.degraded is False
    assert any(t.tool_id == asset.tool_id for t in response.injected_tools)
    assert response.total_tokens <= 2000
    for tool in response.injected_tools:
        compact = tool.compact_schema
        assert len(compact["name"]) > 0 and "summary" in compact

    # -- Task C: same tool again → REUSE_INC, hit_count +1, no new asset ---------
    interceptor_c = TraceInterceptor(
        InterceptorConfig(wal_path=str(tmp_path / "wal_c.jsonl"))
    )
    interceptor_c.on_tool_executed(make_trace("task_c", invoke_count=2))
    events_c = interceptor_c.drain_for_processing(10)
    assert len(events_c) == 1
    result_c = gate.normalize_and_sanitize(events_c[0])
    assert result_c.status is SanitizeStatus.PASS
    asset_c = result_c.normalized_asset
    assert asset_c is not None
    third = router.evaluate(asset_c)
    assert third.action is DedupAction.ACTION_REUSE_INC
    assert third.matched_tool_id == asset.tool_id
    metrics = store.increment_metric(asset.tool_id, "invoke_count", 1)
    assert metrics.hit_count >= 1  # bumped atomically by the dedup funnel
    assert len(store.list_assets()) == 1  # no duplicate asset was created
    interceptor.close()
    interceptor_c.close()

    # -- Simulated outage: health down → injection skipped, task unaffected ------
    health.set_state("registry", False)
    health.probe()
    outage_response = injector.retrieve_and_inject(
        PreflightRequest(
            task_id="task_d",
            user_id="bob",
            user_namespaces=["team_demo/proj_demo"],
            prompt_intent=INTENT,
            top_k=3,
        )
    )
    assert outage_response.injected_tools == []
    assert outage_response.degraded is True

    # -- Simulated outage: store unreachable → candidates-only, flagged ----------
    class DownStore(SqliteAssetStore):
        def list_assets(self, namespace=None, status=None):  # type: ignore[override]
            raise RuntimeError("storage down")

    degraded_store_injector = PreflightInjector(
        candidates=[asset], store=DownStore(), health=StaticProbeSet(
            {"registry": True, "snapshot": True}
        )
    )
    fallback = degraded_store_injector.retrieve_and_inject(
        PreflightRequest(
            task_id="task_e",
            user_id="bob",
            user_namespaces=["team_demo/proj_demo"],
            prompt_intent=INTENT,
            top_k=3,
        )
    )
    assert fallback.degraded is True
    assert any(t.tool_id == asset.tool_id for t in fallback.injected_tools)

    # -- Spool: degraded captures are kept, never leaked --------------------------
    spool = DegradedEventSpool(tmp_path / "spool.jsonl")
    spool.record(
        {
            "event_id": events_c[0].event_id,
            "task_id": "task_c",
            "user_id": "alice",
            "namespace_hint": "team_demo/proj_demo",
            "tool_name": "normalize_phone_cn",
            "raw_payload": "api_key = 'sk-live-LEAKCHECK1234567890'",
        }
    )
    on_disk = (tmp_path / "spool.jsonl").read_text(encoding="utf-8")
    assert "LEAKCHECK" not in on_disk
    assert spool.pending() == 1
