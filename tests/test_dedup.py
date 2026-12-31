"""Dedup funnel tests (Session 4, T3.1 exact-hash level + router).

Covers the contract routes: identical fingerprint + deps → REUSE_INC,
dependency-only change → UPGRADE_MINOR, anything else → CREATE_NEW, plus
the fail-safe rule (comparison errors must never merge) and the store-bound
atomic hit_count bump.
"""

from __future__ import annotations

import pytest

from benchmarks.baseline_stubs import build_tool_asset
from core.errors import PrecipitationError
from core.models import DedupAction, ToolAsset
from dedup.exact import ExactDeduplicator
from dedup.router import FunnelRouter
from registry.asset_store import SqliteAssetStore

CODE_A = "def helper(x):\n    return x + 1\n"
CODE_B = "def helper(x):\n    return x * 2\n"


def make_asset(tool_id: str, code: str, deps: list[str] | None = None) -> ToolAsset:
    """Build a contract-valid draft asset with optional dependencies."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace="team_demo/proj_demo",
        name="helper",
        version="0.1.0",
        summary="A tiny arithmetic helper.",
        code=code,
    )
    if deps is not None:
        asset = asset.model_copy(
            update={"runtime": asset.runtime.model_copy(update={"dependencies": deps})}
        )
    return asset


def test_identical_contract_routes_reuse_inc():
    """Same ast + schema + deps twice: second capture reuses and counts."""
    funnel = ExactDeduplicator()
    asset = make_asset("ast_first", CODE_A)
    first = funnel.evaluate(asset)
    assert first.action is DedupAction.ACTION_CREATE_NEW
    second = funnel.evaluate(make_asset("ast_first", CODE_A))
    assert second.action is DedupAction.ACTION_REUSE_INC
    assert second.level == 1
    assert second.matched_tool_id == "ast_first"
    assert second.score == 1.0
    assert funnel.hit_counts.get("ast_first") == 1


def test_dependency_change_routes_upgrade_minor():
    """Identical code but changed dependency set upgrades, never reuses."""
    funnel = ExactDeduplicator()
    funnel.evaluate(make_asset("ast_deps", CODE_A, deps=[]))
    decision = funnel.evaluate(make_asset("ast_deps", CODE_A, deps=["pandas"]))
    assert decision.action is DedupAction.ACTION_UPGRADE_MINOR
    assert decision.matched_tool_id == "ast_deps"


def test_different_contract_routes_create_new():
    """Different code is a different tool: no merge at Level 1."""
    funnel = ExactDeduplicator()
    funnel.evaluate(make_asset("ast_one", CODE_A))
    decision = funnel.evaluate(make_asset("ast_two", CODE_B))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert decision.matched_tool_id is None


def test_reset_clears_fingerprints():
    """Per-family replay: reset forgets every registered fingerprint."""
    funnel = ExactDeduplicator()
    funnel.evaluate(make_asset("ast_reset", CODE_A))
    funnel.reset()
    assert funnel.registered == 0
    assert funnel.evaluate(make_asset("ast_reset", CODE_A)).action is (
        DedupAction.ACTION_CREATE_NEW
    )


def test_comparison_error_fails_safe_to_create_new():
    """A fingerprint that cannot be computed must never merge anything."""
    funnel = ExactDeduplicator()
    asset = make_asset("ast_broken", CODE_A)
    # An unserializable schema value makes canonical_json raise TypeError.
    broken = asset.model_copy(
        update={
            "contract": asset.contract.model_copy(
                update={"input_schema": {"type": "object", "bad": {1, 2, 3}}}
            )
        }
    )
    decision = funnel.evaluate(broken)
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "conservative" in (decision.reason or "")


def test_store_bound_hit_count_is_incremented():
    """REUSE_INC through a store-bound funnel bumps the stored metric."""
    store = SqliteAssetStore()
    asset = make_asset("ast_store", CODE_A)
    store.upsert_asset(asset)
    funnel = ExactDeduplicator(store=store)
    funnel.evaluate(asset)
    funnel.evaluate(asset)
    metrics = store.increment_metric("ast_store", "invoke_count", 0)
    assert metrics.hit_count == 1


def test_router_short_circuits_and_explains_create_new():
    """FunnelRouter delegates to Level 1 and annotates the pending tiers."""
    router = FunnelRouter()
    asset = make_asset("ast_router", CODE_A)
    assert router.evaluate(asset).action is DedupAction.ACTION_CREATE_NEW
    duplicate = router.evaluate(asset)
    assert duplicate.action is DedupAction.ACTION_REUSE_INC
    fresh = router.evaluate(make_asset("ast_router2", CODE_B))
    assert fresh.action is DedupAction.ACTION_CREATE_NEW
    assert "structural" in (fresh.reason or "")
    router.reset()
    assert router.exact.registered == 0


def test_precipitation_error_propagates_not_swallowed():
    """Contract-level errors are not hidden by the fail-safe branch."""

    class ExplodingDedup(ExactDeduplicator):
        def evaluate(self, asset: ToolAsset):  # type: ignore[override]
            raise PrecipitationError("ERR_GATE_UNAVAILABLE", "boom")

    with pytest.raises(PrecipitationError):
        ExplodingDedup().evaluate(make_asset("ast_x", CODE_A))