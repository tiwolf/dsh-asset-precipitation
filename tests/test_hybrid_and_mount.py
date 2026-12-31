"""Session 7 acceptance tests: hybrid retrieval, reranking, lazy mounting.

Covers the T4.3a/b vector tier (TF-IDF embedder stability, remote timeout,
incremental vector index, RRF fusion, BM25 degradation), the T4.4 reranker
(Bayesian smoothing, exploration slots, weight validation), the T5.2 lazy
mounter (native + MCP two-phase, authorization gates, degradation handles,
P95 < 1 s), and the Session 7 preflight wiring (hybrid on/off, rerank on/off,
vector-failure degradation).
"""

from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from benchmarks.baseline_stubs import build_tool_asset
from core.models import (
    MountRequest,
    MountStatus,
    PreflightRequest,
    Protocol,
    ToolMetrics,
    ToolStatus,
)
from injector.lazy_mounter import LazyMounter, MountConfig
from injector.preflight import PreflightConfig, PreflightInjector
from registry.hybrid_search import (
    HybridConfig,
    HybridSearcher,
    LocalTfIdfEmbedder,
    RemoteEmbeddingProvider,
    VectorIndex,
    VectorServiceTimeout,
)
from registry.reranker import (
    RerankConfig,
    RerankItem,
    Reranker,
    bayesian_success_rate,
)
from registry.snapshot_store import LocalSnapshotStore

CODE = "def mount_tool(rows):\n    return len(rows)\n"

NS = "team_demo/proj_demo"


def make_asset(tool_id: str, name: str, **kwargs) -> object:
    """Build one contract-valid candidate asset (test helper)."""
    return build_tool_asset(
        tool_id=tool_id,
        namespace=NS,
        name=name,
        version=kwargs.pop("version", "0.1.0"),
        summary=kwargs.pop("summary", "Processes rows for the test suite."),
        code=kwargs.pop("code", CODE),
        **kwargs,
    )


def make_request(intent: str, **kwargs) -> PreflightRequest:
    """Build a preflight request scoped to the test namespace."""
    return PreflightRequest(
        task_id=kwargs.pop("task_id", "task_s7"),
        user_id=kwargs.pop("user_id", "user_a"),
        user_namespaces=kwargs.pop("user_namespaces", [NS]),
        prompt_intent=intent,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# T4.3a — TF-IDF embedder (zero-dependency fallback)
# ---------------------------------------------------------------------------


def test_tfidf_embed_requires_fit_then_is_stable():
    """embed before fit fails loud; a frozen vocabulary keeps vectors stable."""
    embedder = LocalTfIdfEmbedder()
    assert embedder.fitted is False
    with pytest.raises(ValueError):
        embedder.embed("anything")
    embedder.fit(["alpha beta", "beta gamma"])
    assert embedder.fitted is True
    with pytest.raises(ValueError):
        embedder.fit(["another corpus"])  # one-shot: re-fit is rejected
    first = embedder.embed("alpha beta")
    second = embedder.embed("alpha beta")
    assert first == second  # incremental stability: same text, same vector
    assert abs(math.sqrt(sum(v * v for v in first)) - 1.0) < 1e-9  # L2-normalized
    assert embedder.embed("zzz totally unknown") == [0.0] * len(first)


def test_remote_provider_enforces_hard_timeout():
    """A slow embedding backend raises VectorServiceTimeout instead of blocking."""
    slow = RemoteEmbeddingProvider(
        lambda text: time.sleep(0.05) or [1.0, 0.0], timeout_ms=10.0
    )
    with pytest.raises(VectorServiceTimeout):
        slow.embed("query")
    fast = RemoteEmbeddingProvider(lambda text: [1.0, 2.0], timeout_ms=1000.0)
    assert fast.embed("query") == [1.0, 2.0]
    with pytest.raises(ValueError):
        RemoteEmbeddingProvider(lambda text: [1.0], timeout_ms=0.0)


# ---------------------------------------------------------------------------
# T4.3b — vector index + RRF fusion
# ---------------------------------------------------------------------------


def test_vector_index_incremental_upsert_delete():
    """Upsert is immediate (visibility SLA); delete removes; scores are cosine."""
    index = VectorIndex()
    index.upsert("a", [3.0, 0.0])
    index.upsert("b", [0.0, 5.0])
    index.upsert("c", [1.0, 1.0])
    assert len(index) == 3
    hits = index.search([1.0, 0.0], top_k=3)
    assert [tool_id for tool_id, _ in hits] == ["a", "c"]  # b has cosine 0
    assert hits[0][1] == pytest.approx(1.0)
    index.upsert("a", [0.0, 3.0])  # replace: a now orthogonal to the query
    assert "a" not in [tool_id for tool_id, _ in index.search([1.0, 0.0], 3)]
    index.delete("c")
    assert len(index) == 2
    index.delete("missing")  # no-op


class _StubBM25:
    """Deterministic keyword tier for fusion tests."""

    def search(self, query, top_n):  # noqa: ANN001, ANN202 — duck-typed tier
        return [("t1", 5.0), ("t2", 3.0)]


class _StubVector:
    """Deterministic dense tier for fusion tests."""

    def search(self, vector, top_k):  # noqa: ANN001, ANN202 — duck-typed tier
        return [("t2", 0.9), ("t3", 0.8)]


class _StubEmbedder:
    """Instant embedder for fusion tests."""

    fitted = True

    def embed(self, text):  # noqa: ANN001, ANN202 — duck-typed provider
        return [1.0]


def test_rrf_fusion_merges_both_tiers():
    """A tool ranked by both tiers outranks a single-tier top hit."""
    searcher = HybridSearcher(
        _StubBM25(), _StubVector(), _StubEmbedder(), HybridConfig(rrf_k=60)
    )
    result = searcher.search("query", top_k=10)
    # t2: BM25 rank 2 + vector rank 1 -> 1/62 + 1/61; t1: 1/61; t3: 1/62.
    assert [tool_id for tool_id, _ in result.ranked] == ["t2", "t1", "t3"]
    assert result.degraded is False
    assert result.vector_used is True


def test_vector_timeout_degrades_to_bm25():
    """A hung vector tier serves the BM25 list and flags degradation."""

    class _SlowEmbedder:
        fitted = True

        def embed(self, text):  # noqa: ANN001, ANN202
            time.sleep(0.05)
            return [1.0]

    searcher = HybridSearcher(
        _StubBM25(), _StubVector(), _SlowEmbedder(), HybridConfig(vector_timeout_ms=10.0)
    )
    result = searcher.search("query", top_k=10)
    assert result.degraded is True
    assert result.vector_used is False
    assert [tool_id for tool_id, _ in result.ranked] == ["t1", "t2"]  # BM25 only


def test_vector_failure_never_raises():
    """An exploding vector tier degrades instead of propagating."""

    class _BrokenEmbedder:
        fitted = True

        def embed(self, text):  # noqa: ANN001, ANN202
            raise RuntimeError("embedding backend down")

    searcher = HybridSearcher(
        _StubBM25(), _StubVector(), _BrokenEmbedder(), HybridConfig()
    )
    result = searcher.search("query", top_k=10)
    assert result.degraded is True
    assert [tool_id for tool_id, _ in result.ranked] == ["t1", "t2"]


def test_hybrid_config_fails_loud():
    """Impossible fusion/timeout knobs are rejected at construction."""
    with pytest.raises(ValueError):
        HybridConfig(rrf_k=0)
    with pytest.raises(ValueError):
        HybridConfig(vector_timeout_ms=-1.0)
    with pytest.raises(ValueError):
        HybridConfig(tier_top_n=0)


# ---------------------------------------------------------------------------
# T4.4 — reranker
# ---------------------------------------------------------------------------


def test_bayesian_smoothing_blocks_one_hit_wonders():
    """A 1/1 record cannot outrank an established 90/100 record."""
    lucky = bayesian_success_rate(1, 1)
    established = bayesian_success_rate(90, 100)
    assert lucky == pytest.approx(9.0 / 11.0)
    assert established == pytest.approx(98.0 / 110.0)
    assert lucky < established


def test_rerank_weights_must_sum_to_one():
    """Misconfigured weight vectors fail loud at construction."""
    with pytest.raises(ValueError):
        RerankConfig(relevance_weight=0.5, success_weight=0.3, popularity_weight=0.3)
    with pytest.raises(ValueError):
        RerankConfig(relevance_weight=-0.1, success_weight=0.6, popularity_weight=0.5)


def _item(tool_id: str, relevance: float, hits: int, invokes: int, age_days: int) -> RerankItem:
    """Build one rerank candidate (helper)."""
    return RerankItem(
        tool_id=tool_id,
        relevance=relevance,
        metrics=ToolMetrics(
            hit_count=hits, invoke_count=invokes, success_count=int(invokes * 0.9)
        ),
        created_at=datetime.now(timezone.utc) - timedelta(days=age_days),
    )


def test_rerank_orders_by_composite_and_respects_top_k():
    """Identical usage metrics: composite order follows relevance."""
    items = [_item(f"ast_t{i}", 1.0 - 0.2 * i, 0, 0, 30) for i in range(5)]
    ranked = Reranker().rerank(items, now=datetime.now(timezone.utc), top_k=3)
    assert len(ranked) == 3
    assert [entry.tool_id for entry in ranked] == ["ast_t0", "ast_t1", "ast_t2"]
    assert [entry.rank for entry in ranked] == [1, 2, 3]
    assert ranked[0].score >= ranked[1].score >= ranked[2].score


def test_exploration_slot_replaces_last_for_fresh_tool():
    """A fresh low-hit tool takes the reserved slot; the weakest established drops."""
    established = _item("ast_est", 1.0, 100, 100, 30)
    established2 = _item("ast_est2", 0.9, 90, 90, 30)
    fresh = _item("ast_fresh", 0.1, 0, 0, 0)
    ranked = Reranker().rerank(
        [established, established2, fresh], now=datetime.now(timezone.utc), top_k=2
    )
    assert len(ranked) == 2
    ids = [entry.tool_id for entry in ranked]
    assert ids == ["ast_est", "ast_fresh"]  # ast_est2 displaced by the slot
    assert next(e for e in ranked if e.tool_id == "ast_fresh").is_exploration_slot is True
    assert next(e for e in ranked if e.tool_id == "ast_est").is_exploration_slot is False


def test_exploration_slot_is_non_destructive_when_fresh_is_top():
    """A fresh tool already on the board is only marked, never duplicated."""
    fresh = _item("ast_fresh", 1.0, 0, 0, 0)
    established = _item("ast_est", 0.5, 100, 100, 30)
    ranked = Reranker().rerank(
        [established, fresh], now=datetime.now(timezone.utc), top_k=2
    )
    assert len(ranked) == 2
    assert len({entry.tool_id for entry in ranked}) == 2  # no duplicates
    top = next(e for e in ranked if e.tool_id == "ast_fresh")
    assert top.is_exploration_slot is True
    assert top.rank == 1


def test_rerank_empty_input():
    """Empty candidate lists yield empty rankings."""
    assert Reranker().rerank([], now=datetime.now(timezone.utc), top_k=5) == []


# ---------------------------------------------------------------------------
# T5.2 — lazy mounter
# ---------------------------------------------------------------------------


class _StubStore:
    """Minimal asset-metadata source for mounter tests."""

    def __init__(self, assets):  # noqa: ANN001
        self._assets = list(assets)

    def list_assets(self):
        return list(self._assets)


class _DenyRBAC:
    def can_view(self, user_id, asset):  # noqa: ANN001, ANN202
        return False


class _AllowRBAC:
    def can_view(self, user_id, asset):  # noqa: ANN001, ANN202
        return True


def _native_mounter(tmp_path, assets, **kwargs):
    """Wire a mounter over snapshots stored under tmp_path (helper)."""
    snapshots = LocalSnapshotStore(tmp_path / "snapshots")
    for asset in assets:
        snapshots.put_snapshot(asset.tool_id, asset.version, CODE.encode())
    return LazyMounter(_StubStore(assets), snapshots, **kwargs)


def test_native_mount_materializes_isolated_dir(tmp_path):
    """First call pulls the snapshot into an isolated executable directory."""
    asset = make_asset("ast_mount1", "mount_tool")
    mounter = _native_mounter(tmp_path, [asset])
    handle = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mount1", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.MOUNTED
    assert handle.mount_ref["entrypoint"] == "tool.py"
    exec_dir = handle.mount_ref["exec_dir"]
    assert os.path.isdir(exec_dir)
    with open(os.path.join(exec_dir, "tool.py"), "rb") as fh:
        assert fh.read() == CODE.encode()


def test_mount_missing_dependency_returns_fallback(tmp_path):
    """An unsatisfiable dependency degrades to the structured fallback hint."""
    asset = make_asset("ast_mount2", "dep_tool")
    asset = asset.model_copy(
        update={
            "runtime": asset.runtime.model_copy(
                update={"dependencies": ["totally_missing_pkg_xyz123"]}
            )
        }
    )
    mounter = _native_mounter(tmp_path, [asset])
    handle = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mount2", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.FAILED
    assert "missing dependency" in (handle.fallback_hint or "")


def test_mount_unauthorized_env_returns_fallback(tmp_path):
    """Unmet required_env_vars gate the mount with a structured hint."""
    asset = make_asset(
        "ast_mount3", "env_tool", env_vars=["S7_MUST_NOT_EXIST_VAR_XYZ"]
    )
    mounter = _native_mounter(tmp_path, [asset])
    handle = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mount3", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.FAILED
    assert "required env vars" in (handle.fallback_hint or "")


def test_mount_rbac_denial_and_unknown_tool(tmp_path):
    """RBAC denials and unknown ids both degrade — never raise."""
    asset = make_asset("ast_mount4", "rbac_tool")
    denied = _native_mounter(tmp_path, [asset], rbac=_DenyRBAC())
    handle = denied.mount_and_prepare(
        MountRequest(tool_id="ast_mount4", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.FAILED
    assert "not authorized" in (handle.fallback_hint or "")

    mounter = _native_mounter(tmp_path, [asset])
    missing = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_nope", user_id="user_a")
    )
    assert missing.mount_status is MountStatus.FAILED
    assert "not found" in (missing.fallback_hint or "")


def test_mcp_two_phase_schema_then_activation(tmp_path):
    """Phase 1 registers schema only; the first call activates the pooled conn."""
    asset = make_asset("ast_mcp1", "mcp_tool", protocol=Protocol.MCP_TOOL)
    calls: list[str] = []

    def connector(target):  # noqa: ANN001
        calls.append(target.tool_id)
        return f"conn://{target.tool_id}"

    mounter = _native_mounter(tmp_path, [asset], connector=connector)
    mounter.register_schema(asset)
    assert calls == []  # phase 1 never touches the connection

    handle = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mcp1", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.MOUNTED
    assert handle.mount_ref["connection"] == "conn://ast_mcp1"
    assert handle.mount_ref["schema_registered"] is True
    assert handle.lease_expires_at is not None
    assert calls == ["ast_mcp1"]

    again = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mcp1", user_id="user_a")
    )
    assert again.mount_ref["connection"] == handle.mount_ref["connection"]
    assert calls == ["ast_mcp1"]  # pooled: no second activation


def test_mcp_idle_connection_recycled(tmp_path):
    """Idle pooled connections are reclaimed after the configured lifetime."""
    asset = make_asset("ast_mcp2", "mcp_idle", protocol=Protocol.MCP_TOOL)
    mounter = _native_mounter(
        tmp_path, [asset], config=MountConfig(idle_recycle_sec=0.01)
    )
    mounter.mount_and_prepare(MountRequest(tool_id="ast_mcp2", user_id="user_a"))
    time.sleep(0.02)
    assert mounter.recycle_idle() == 1
    # Next call re-activates (lease expired with the pool entry).
    handle = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mcp2", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.MOUNTED


def test_mount_connector_failure_never_raises(tmp_path):
    """An exploding connector degrades into the fallback handle."""

    def broken(target):  # noqa: ANN001
        raise RuntimeError("backend down")

    asset = make_asset("ast_mcp3", "mcp_broken", protocol=Protocol.MCP_TOOL)
    mounter = _native_mounter(tmp_path, [asset], connector=broken)
    handle = mounter.mount_and_prepare(
        MountRequest(tool_id="ast_mcp3", user_id="user_a")
    )
    assert handle.mount_status is MountStatus.FAILED
    assert "backend down" in (handle.fallback_hint or "")


def test_mount_config_fails_loud():
    """Impossible mounter knobs are rejected at construction."""
    with pytest.raises(ValueError):
        MountConfig(idle_recycle_sec=0.0)
    with pytest.raises(ValueError):
        MountConfig(fallback_template="no placeholder here")


def test_mount_p95_under_one_second(tmp_path):
    """200 first-call mounts over a seeded store stay under the 1 s P95 budget."""
    assets = [make_asset(f"ast_p95_{i}", f"p95_tool_{i}") for i in range(20)]
    mounter = _native_mounter(tmp_path, assets)
    times: list[float] = []
    for i in range(200):
        request = MountRequest(tool_id=f"ast_p95_{i % 20}", user_id="user_a")
        started = time.perf_counter()
        handle = mounter.mount_and_prepare(request)
        times.append(time.perf_counter() - started)
        assert handle.mount_status is MountStatus.MOUNTED
    times.sort()
    p95 = times[int(len(times) * 0.95) - 1]
    assert p95 < 1.0, f"mount P95 {p95:.3f}s exceeds the 1s budget"


# ---------------------------------------------------------------------------
# Session 7 preflight wiring
# ---------------------------------------------------------------------------


def test_preflight_hybrid_tier_serves_and_stays_healthy():
    """The hybrid tier injects results without marking degradation."""
    candidates = [
        make_asset("ast_h1", "csv_export_tool", summary="Exports rows as CSV text."),
        make_asset("ast_h2", "json_parse_tool", summary="Parses JSON documents."),
        make_asset("ast_h3", "http_call_tool", summary="Calls HTTP endpoints."),
    ]
    injector = PreflightInjector(candidates=candidates)
    response = injector.retrieve_and_inject(
        make_request("export csv rows", top_k=3)
    )
    assert len(response.injected_tools) > 0
    assert response.degraded is False
    assert response.injected_tools[0].tool_id == "ast_h1"


def test_preflight_vector_failure_degrades_to_bm25():
    """A broken vector tier still injects via BM25, flagged degraded."""

    class _BrokenEmbedder:
        fitted = True

        def embed(self, text):  # noqa: ANN001, ANN202
            raise RuntimeError("vector service down")

    candidates = [make_asset("ast_v1", "csv_export_tool")]
    injector = PreflightInjector(candidates=candidates)
    injector._embedder = _BrokenEmbedder()  # noqa: SLF001 — fault injection
    response = injector.retrieve_and_inject(make_request("csv export", top_k=3))
    assert response.degraded is True
    assert len(response.injected_tools) > 0  # BM25 fallback served


def test_preflight_vector_tier_can_be_disabled():
    """Disabling the vector tier serves pure BM25 without degradation."""
    candidates = [make_asset("ast_v2", "csv_export_tool")]
    injector = PreflightInjector(
        candidates=candidates, config=PreflightConfig(vector_tier_enabled=False)
    )
    assert injector._searcher is None  # noqa: SLF001 — wiring assertion
    response = injector.retrieve_and_inject(make_request("csv export", top_k=3))
    assert len(response.injected_tools) > 0
    assert response.degraded is False


def test_preflight_rerank_disabled_falls_back_to_status_slots():
    """With reranking off, exploration marks come from asset status alone."""
    verified = make_asset("ast_r1", "verified_tool").model_copy(
        update={"status": ToolStatus.VERIFIED}
    )
    draft = make_asset("ast_r2", "draft_tool").model_copy(
        update={"status": ToolStatus.DRAFT}
    )
    injector = PreflightInjector(
        candidates=[verified, draft], config=PreflightConfig(rerank_enabled=False)
    )
    response = injector.retrieve_and_inject(make_request("tool", top_k=5))
    by_id = {t.tool_id: t for t in response.injected_tools}
    assert by_id["ast_r1"].is_exploration_slot is False
    assert by_id["ast_r2"].is_exploration_slot is True