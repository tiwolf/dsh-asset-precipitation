"""Preflight injection tests (Session 4, T5.1).

Covers Top-K behavior, the per-tool/total token budgets, exploration slots,
namespace + RBAC visibility filtering, and every Fail-Open path (unhealthy
probe, unreachable registry, blown latency deadline).
"""

from __future__ import annotations

import json

from benchmarks.baseline_stubs import build_tool_asset
from core.models import PreflightRequest, ToolAsset, ToolStatus
from governance.health import StaticProbeSet
from governance.rbac import RoleBasedAccessControl
from core.models import UserRole
from injector.preflight import PreflightConfig, PreflightInjector, estimate_tokens

CODE = "def export_csv(rows):\n    return ','.join(rows)\n"


def make_asset(
    tool_id: str,
    name: str,
    summary: str = "Exports rows as CSV text.",
    namespace: str = "team_demo/proj_demo",
    status: ToolStatus = ToolStatus.VERIFIED,
) -> ToolAsset:
    """Build one contract-valid candidate asset."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace=namespace,
        name=name,
        version="0.1.0",
        summary=summary,
        code=CODE,
    )
    return asset.model_copy(update={"status": status})


def make_request(intent: str, **kwargs) -> PreflightRequest:
    """Build a preflight request with the test namespace allow-list."""
    return PreflightRequest(
        task_id=kwargs.pop("task_id", "task_x"),
        user_id=kwargs.pop("user_id", "user_a"),
        user_namespaces=kwargs.pop("user_namespaces", ["team_demo/proj_demo"]),
        prompt_intent=intent,
        **kwargs,
    )


def test_top_k_default_and_cap():
    """Eight matching candidates: only the Top-K budget gets injected."""
    candidates = [
        make_asset(f"ast_{i}", f"export_tool_{i}") for i in range(8)
    ]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("export tool csv"))
    assert 0 < len(response.injected_tools) <= 5
    assert response.total_tokens <= 2000


def test_per_tool_budget_is_enforced():
    """Every injected compact schema stays under 400 estimated tokens."""
    huge = "x" * 4000
    candidates = [make_asset("ast_huge", "chatty_tool", summary=huge)]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("chatty tool"))
    assert len(response.injected_tools) == 1
    tool = response.injected_tools[0]
    assert estimate_tokens(tool.compact_schema) <= 400


def test_total_budget_stops_injection():
    """Six ~346-token tools: the sixth would breach 2000 and is dropped."""
    candidates = [
        make_asset(f"ast_b{i}", f"bulk_tool_{i}", summary="y" * 1300)
        for i in range(6)
    ]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("bulk tool", top_k=6))
    assert len(response.injected_tools) == 5  # budget stopped the sixth
    assert response.total_tokens <= 2000
    for tool in response.injected_tools:
        assert estimate_tokens(tool.compact_schema) <= 400


def test_exploration_slots_mark_unverified_assets():
    """Fresh/low-hit assets are explored; established tools are not (T4.4).

    The reranker reserves its exploration slot for recently registered tools
    (<= 7 days) with little usage (hit_count < 5); a VERIFIED tool with long
    history leaves the exploration pool, while a fresh DRAFT stays flagged.
    """
    from datetime import datetime, timedelta, timezone

    old = datetime.now(timezone.utc) - timedelta(days=30)
    candidates = [
        make_asset("ast_v", "verified_tool", status=ToolStatus.VERIFIED),
        make_asset("ast_d", "draft_tool", status=ToolStatus.DRAFT),
    ]
    candidates[0] = candidates[0].model_copy(
        update={
            "audit_meta": candidates[0].audit_meta.model_copy(
                update={"created_at": old, "updated_at": old}
            ),
            "metrics": candidates[0].metrics.model_copy(
                update={"hit_count": 120, "invoke_count": 100, "success_count": 95}
            ),
        }
    )
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("tool", top_k=5))
    by_id = {t.tool_id: t for t in response.injected_tools}
    assert by_id["ast_v"].is_exploration_slot is False
    assert by_id["ast_d"].is_exploration_slot is True


def test_quarantined_assets_are_never_injected():
    """Quarantine is absolute: the asset never reaches a task context."""
    candidates = [
        make_asset("ast_q", "quarantined_tool", status=ToolStatus.QUARANTINED),
        make_asset("ast_ok", "healthy_tool"),
    ]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("quarantined healthy tool"))
    ids = {t.tool_id for t in response.injected_tools}
    assert "ast_q" not in ids
    assert "ast_ok" in ids


def test_namespace_filter_hides_foreign_assets():
    """Assets outside the request's namespaces are invisible."""
    candidates = [
        make_asset("ast_home", "home_tool", namespace="team_demo/proj_demo"),
        make_asset("ast_foreign", "foreign_tool", namespace="other/ns"),
    ]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("home foreign tool"))
    ids = {t.tool_id for t in response.injected_tools}
    assert ids == {"ast_home"}


def test_rbac_filter_denies_unauthorized_viewers():
    """With RBAC wired, only viewable assets are injected."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("user_a", UserRole.MEMBER, namespaces={"team_demo/proj_demo"})
    candidates = [
        make_asset("ast_home", "home_tool", namespace="team_demo/proj_demo"),
        make_asset("ast_foreign", "foreign_tool", namespace="other/ns"),
    ]
    injector = PreflightInjector(candidates=candidates, rbac=rbac)
    response = injector.retrieve_and_inject(make_request("home foreign tool"))
    ids = {t.tool_id for t in response.injected_tools}
    assert ids == {"ast_home"}


def test_unhealthy_registry_degrades_to_empty_injection():
    """A down critical service skips injection without raising."""
    health = StaticProbeSet({"registry": True, "snapshot": True})
    health.probe()
    health.set_state("registry", False)
    health.probe()
    injector = PreflightInjector(candidates=[make_asset("ast_x", "tool_x")], health=health)
    response = injector.retrieve_and_inject(make_request("tool x"))
    assert response.injected_tools == []
    assert response.degraded is True


def test_unreachable_store_falls_back_to_candidates_degraded():
    """A raising registry still allows candidate-only injection, flagged."""

    class BrokenStore:
        def list_assets(self, namespace=None, status=None):
            raise RuntimeError("connection refused")

    injector = PreflightInjector(
        candidates=[make_asset("ast_c", "candidate_tool")], store=BrokenStore()
    )
    response = injector.retrieve_and_inject(make_request("candidate tool"))
    assert response.degraded is True
    assert {t.tool_id for t in response.injected_tools} == {"ast_c"}


def test_empty_pool_degrades_open():
    """No candidates and no store: empty degraded response, never an error."""
    injector = PreflightInjector()
    response = injector.retrieve_and_inject(make_request("anything"))
    assert response.injected_tools == []
    assert response.degraded is True


def test_latency_is_reported_and_within_cutoff():
    """Small pools finish far below the hard cutoff with real latency."""
    candidates = [make_asset(f"ast_l{i}", f"latency_tool_{i}") for i in range(5)]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(make_request("latency tool", top_k=5))
    assert response.latency_ms >= 0.0
    assert response.latency_ms < 500.0


def test_compact_schema_json_is_serializable():
    """Injected payloads must survive a JSON round trip untouched."""
    injector = PreflightInjector(candidates=[make_asset("ast_j", "json_tool")])
    response = injector.retrieve_and_inject(make_request("json tool"))
    tool = response.injected_tools[0]
    restored = json.loads(json.dumps(tool.compact_schema))
    assert restored == tool.compact_schema
    assert set(restored) == {"name", "summary", "input_schema"}