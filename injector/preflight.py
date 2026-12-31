"""T5.1 preflight injection: Top-K retrieval under a hard token budget.

Session 7 wires the hybrid retrieval tier: BM25 and the TF-IDF-SVD vector
index run in parallel and fuse through Reciprocal Rank Fusion, followed by the
multi-dimensional reranker. A vector-tier failure or timeout degrades to pure
BM25 and marks the response degraded. Every step is Fail-Open: an unhealthy
registry, an exhausted budget, or a blown latency deadline yields an empty, ``degraded``
response — the main task path never sees an exception from preflight.

Budget rules (GOAL.md red line, ARCHITECTURE_CONTRACTS.md §二.4):
per-tool compact schema ≤ 400 tokens, total injection ≤ 2000 tokens,
default Top-K = 5. Token estimates use the contract's ``len(json)//4``
 heuristic so budget enforcement is deterministic and dependency-free.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from core.interfaces import IPreflightInjector, IHealthProbe
from core.models import (
    PREFLIGHT_PER_TOOL_TOKEN_BUDGET,
    PREFLIGHT_TOTAL_TOKEN_BUDGET,
    InjectedTool,
    PreflightRequest,
    PreflightResponse,
    ToolAsset,
    ToolStatus,
)
from registry.bm25 import Bm25Config, Bm25Index, status_factor
from registry.hybrid_search import (
    HybridConfig,
    HybridSearcher,
    LocalTfIdfEmbedder,
    VectorIndex,
)
from registry.reranker import RerankConfig, RerankItem, Reranker, RerankedTool


class PreflightConfig(BaseModel):
    """Deployment-tunable knobs of the injection path."""

    default_top_k: int = Field(default=5, ge=1)
    per_tool_token_budget: int = Field(
        default=PREFLIGHT_PER_TOOL_TOKEN_BUDGET, ge=1
    )
    total_token_budget: int = Field(
        default=PREFLIGHT_TOTAL_TOKEN_BUDGET, ge=1
    )
    hard_cutoff_ms: float = Field(default=500.0, gt=0)
    #: Session 7 hybrid tier: vector search on/off, its timeout, and RRF k.
    vector_tier_enabled: bool = True
    vector_timeout_ms: float = Field(default=100.0, gt=0)
    rrf_k: int = Field(default=60, ge=1)
    #: Session 7 reranking on/off (falls back to raw fusion order when off).
    rerank_enabled: bool = True
    exploration_statuses: tuple[ToolStatus, ...] = (
        ToolStatus.DRAFT,
        ToolStatus.PENDING_ARTIFACT,
    )


def estimate_tokens(payload: Any) -> int:
    """Contract token estimate: serialized length / 4, minimum 1."""
    return max(1, len(json.dumps(payload, ensure_ascii=False)) // 4)


def compact_schema(asset: ToolAsset) -> dict[str, Any]:
    """The compact projection injected into a fresh task context."""
    return {
        "name": asset.name,
        "summary": asset.contract.summary,
        "input_schema": asset.contract.input_schema,
    }


class PreflightInjector(IPreflightInjector):
    """Hybrid (BM25 + vector, RRF-fused) injector with reranking and Fail-Open guards."""

    def __init__(
        self,
        candidates: list[ToolAsset] | None = None,
        store: Any | None = None,
        rbac: Any | None = None,
        health: IHealthProbe | None = None,
        config: PreflightConfig | None = None,
    ) -> None:
        """Wire the injector.

        :param candidates: static candidate pool (benchmark wiring); merged
            with store contents when a store is supplied.
        :param store: optional ``IAssetStore`` for the registered pool.
        :param rbac: optional ``IRBAC`` view filter; unfiltered pools would
            leak private assets across users.
        :param health: optional ``IHealthProbe``; when it reports degraded,
            injection is skipped entirely (Fail-Open).
        :param config: budget/latency/retrieval tunables.
        """
        self._candidates = list(candidates or [])
        self._store = store
        self._rbac = rbac
        self._health = health
        self._config = config or PreflightConfig()
        self._registry_degraded = False
        self._bm25_config = Bm25Config()
        self._embedder: LocalTfIdfEmbedder | None = None
        self._vector_index: VectorIndex | None = None
        self._index_versions: dict[str, str] = {}
        self._searcher: HybridSearcher | None = None
        if self._config.vector_tier_enabled:
            self._searcher = self._build_searcher()
        self._reranker = (
            Reranker(RerankConfig()) if self._config.rerank_enabled else None
        )

    # -- IPreflightInjector ------------------------------------------------------

    def retrieve_and_inject(self, request: PreflightRequest) -> PreflightResponse:
        """Retrieve and inject tools for one task preflight.

        :param request: preflight request (intent, namespaces, Top-K).
        :returns: injected compact schemas within budget, or an empty
            ``degraded`` response whenever a dependency is unhealthy.
        """
        started = time.perf_counter()
        pool = self._build_pool(request)

        if self._health is not None and self._health.preflight_degraded():
            return self._response([], 0, True, started)

        if not pool:
            # Nothing to retrieve from and no registry to ask: Fail-Open.
            return self._response([], 0, True, started)

        query = " ".join(
            part for part in [request.prompt_intent, *request.context_entities] if part
        )
        ranked, vector_degraded = self._ranked_candidates(pool, query)

        asset_by_id = {asset.tool_id: asset for asset in pool}
        items: list[RerankItem] = []
        for tool_id, score in ranked:
            asset = asset_by_id.get(tool_id)
            if asset is None:
                continue
            factor = status_factor(asset.status, self._bm25_config)
            if factor is None:  # Quarantined/Deprecated: never inject.
                continue
            effective = score * factor
            if effective <= 0.0:
                continue
            items.append(
                RerankItem(
                    tool_id=tool_id,
                    relevance=effective,
                    metrics=asset.metrics,
                    created_at=asset.audit_meta.created_at,
                )
            )

        ordered = self._order_items(items, request.top_k)

        injected: list[InjectedTool] = []
        total_tokens = 0
        for entry in ordered:
            asset = asset_by_id[entry.tool_id]
            compact = compact_schema(asset)
            tokens = estimate_tokens(compact)
            if tokens > self._config.per_tool_token_budget:
                compact, tokens = self._shrink(compact, tokens)
            if total_tokens + tokens > self._config.total_token_budget:
                break  # budget exhausted: stop injecting, never truncate mid-schema
            injected.append(
                InjectedTool(
                    tool_id=asset.tool_id,
                    name=asset.name,
                    version=asset.version,
                    status=asset.status,
                    is_exploration_slot=entry.is_exploration_slot
                    or asset.status in self._config.exploration_statuses,
                    score=entry.score,
                    compact_schema=compact,
                )
            )
            total_tokens += tokens

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if elapsed_ms > self._config.hard_cutoff_ms:
            # Hard deadline blown: Fail-Open, the task proceeds uninjected.
            return self._response([], 0, True, started)
        return self._response(injected, total_tokens, vector_degraded, started)

    # -- internals -----------------------------------------------------------------

    def _build_pool(self, request: PreflightRequest) -> list[ToolAsset]:
        """Assemble the visible candidate pool (namespace + RBAC filtered)."""
        self._registry_degraded = False
        pool: dict[str, ToolAsset] = {}
        for asset in self._candidates:
            pool[asset.tool_id] = asset
        if self._store is not None:
            try:
                for asset in self._store.list_assets():
                    pool.setdefault(asset.tool_id, asset)
            except Exception:
                # Registry unreachable: candidates-only pool, injection still
                # proceeds (Fail-Open) and the response is marked degraded.
                self._registry_degraded = True

        visible: list[ToolAsset] = []
        for asset in pool.values():
            if request.user_namespaces and asset.namespace not in request.user_namespaces:
                continue
            if self._rbac is not None and not self._rbac.can_view(request.user_id, asset):
                continue
            visible.append(asset)
        return visible

    def _ranked_candidates(
        self, pool: list[ToolAsset], query: str
    ) -> tuple[list[tuple[str, float]], bool]:
        """Hybrid (BM25 + vector RRF) ranking; degrades to pure BM25.

        :param pool: visible candidate assets.
        :param query: joined intent + context-entity text.
        :returns: ``(ranked [(tool_id, score)], vector_degraded)`` — the flag is
            True when the vector tier was enabled but failed or timed out.
        """
        if self._searcher is not None:
            try:
                self._sync_vector_index(pool)
                result = self._searcher.search(query, top_k=len(pool))
                return result.ranked, result.degraded
            except Exception:
                # Vector tier exploded: serve BM25 and mark the response.
                pass
        index = Bm25Index(config=self._bm25_config)
        index.build(pool)
        return index.search(query, top_k=len(pool)), self._searcher is not None

    def _order_items(
        self, items: list[RerankItem], top_k: int
    ) -> list[RerankedTool]:
        """Rerank fused candidates, or fall back to fusion order when disabled."""
        if self._reranker is None or not items:
            return [
                RerankedTool(
                    tool_id=item.tool_id,
                    score=item.relevance,
                    is_exploration_slot=False,
                    rank=rank + 1,
                )
                for rank, item in enumerate(items[:top_k])
            ]
        return self._reranker.rerank(items, now=datetime.now(timezone.utc), top_k=top_k)

    def _build_searcher(self) -> HybridSearcher | None:
        """Wire the hybrid tier (Fail-Open: None on any setup failure).

        :returns: the searcher over the static candidate pool, or None when
            the vector tier cannot start (pure BM25 then serves).
        """
        try:
            embedder = LocalTfIdfEmbedder()
            if self._candidates:
                embedder.fit([self._search_text(a) for a in self._candidates])
            self._embedder = embedder
            self._vector_index = VectorIndex()
            return HybridSearcher(
                Bm25Index(config=self._bm25_config),
                self._vector_index,
                embedder,
                config=HybridConfig(
                    rrf_k=self._config.rrf_k,
                    vector_timeout_ms=self._config.vector_timeout_ms,
                ),
            )
        except Exception:
            return None

    def _sync_vector_index(self, pool: list[ToolAsset]) -> None:
        """Incrementally upsert/delete index entries for the visible pool.

        New or version-changed assets are embedded against the frozen
        vocabulary (visibility SLA <= 5s); assets that left the pool are
        deleted so removed tools stop surfacing.
        """
        if self._embedder is None or self._vector_index is None:
            return
        if not self._embedder.fitted and pool:
            self._embedder.fit([self._search_text(a) for a in pool])
        if not self._embedder.fitted:
            return
        seen: set[str] = set()
        for asset in pool:
            seen.add(asset.tool_id)
            if self._index_versions.get(asset.tool_id) != asset.version:
                vector = self._embedder.embed(self._search_text(asset))
                self._vector_index.upsert(asset.tool_id, vector)
                self._index_versions[asset.tool_id] = asset.version
        for tool_id in list(self._index_versions):
            if tool_id not in seen:
                self._vector_index.delete(tool_id)
                del self._index_versions[tool_id]

    @staticmethod
    def _search_text(asset: ToolAsset) -> str:
        """Text projected into the vector space for one asset."""
        return (
            f"{asset.name} {asset.contract.summary} "
            f"{' '.join(asset.classification.tags)}"
        )

    def _shrink(self, compact: dict[str, Any], tokens: int) -> tuple[dict[str, Any], int]:
        """Progressively shrink a compact schema to the per-tool budget."""
        shrunk = dict(compact)
        summary = shrunk.get("summary", "")
        if isinstance(summary, str) and len(summary) > 40:
            shrunk["summary"] = summary[:40] + "…"
            tokens = estimate_tokens(shrunk)
            if tokens <= self._config.per_tool_token_budget:
                return shrunk, tokens
        # Last resort: drop the input schema detail, keep the type stub.
        schema = shrunk.get("input_schema")
        if isinstance(schema, dict):
            shrunk["input_schema"] = {"type": schema.get("type", "object")}
        tokens = estimate_tokens(shrunk)
        return shrunk, tokens

    def _response(
        self,
        injected: list[InjectedTool],
        total_tokens: int,
        degraded: bool,
        started: float,
    ) -> PreflightResponse:
        """Stamp latency and the registry-degraded flag onto a response."""
        latency_ms = (time.perf_counter() - started) * 1000.0
        registry_degraded = getattr(self, "_registry_degraded", False)
        return PreflightResponse(
            injected_tools=injected,
            total_tokens=total_tokens,
            degraded=degraded or registry_degraded,
            latency_ms=round(latency_ms, 3),
        )