"""Hybrid retrieval: BM25 + dense vector with RRF fusion (Session 7, T4.3a/b).

Two embedding backends implement :class:`~core.interfaces.IEmbeddingProvider`:

* :class:`LocalTfIdfEmbedder` — the zero-dependency fallback. A vocabulary is
  fitted once over the pool corpus; every document becomes a sublinear-TF/IDF
  vector, L2-normalized. Vocabulary and document frequencies are frozen at
  fit time, so embedding a newly registered asset never moves an existing
  vector — the incremental-index property the visibility SLA (≤ 5 s) relies on.
* :class:`RemoteEmbeddingProvider` — adapter around a blocking callable with a
  hard timeout; a blown timeout raises :class:`VectorServiceTimeout`, which the
  searcher converts into BM25-only degradation (ERR_SYS_VECTOR_TIMEOUT policy).

:class:`HybridSearcher` recalls both tiers in parallel (the vector tier runs on
a helper thread under ``vector_timeout_ms``), then fuses the two ranked lists
with Reciprocal Rank Fusion (``score = Σ 1/(rrf_k + rank)``). Any vector-tier
failure degrades to pure BM25 and is reported through ``HybridResult.degraded``
— retrieval never raises into the caller.
"""

from __future__ import annotations

import math
import threading
from collections import Counter
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeoutError
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from core.interfaces import IEmbeddingProvider
from registry.bm25 import Bm25Index, tokenize


class VectorServiceTimeout(RuntimeError):
    """The embedding backend exceeded its hard timeout (ERR_SYS_VECTOR_TIMEOUT)."""


class LocalTfIdfEmbedder(IEmbeddingProvider):
    """Zero-dependency TF-IDF embedder with a frozen, incremental-stable vocabulary."""

    #: Recorded in ``ArtifactRef.embedding_model``.
    MODEL_NAME = "local-tfidf-v1"

    def __init__(self) -> None:
        """Create an unfitted embedder (``fit`` must run before ``embed``)."""
        self._vocab: dict[str, int] = {}
        self._idf: list[float] = []
        self._fitted = False

    @property
    def model_name(self) -> str:
        """Stable identifier recorded on embedded assets."""
        return self.MODEL_NAME

    @property
    def fitted(self) -> bool:
        """True once :meth:`fit` has frozen the vocabulary."""
        return self._fitted

    def fit(self, texts: list[str]) -> None:
        """Fit the vocabulary and IDF table over the corpus.

        Fitting is one-shot per index generation: re-fitting replaces the
        vocabulary, which invalidates previously embedded vectors — incremental
        updates must embed against the *existing* fit instead.

        :param texts: corpus strings (asset name + summary + tags).
        :raises ValueError: when ``fit`` is called twice (restart required).
        """
        if self._fitted:
            raise ValueError("LocalTfIdfEmbedder.fit is one-shot; rebuild the embedder to re-fit")
        df: Counter[str] = Counter()
        vocab: dict[str, int] = {}
        for text in texts:
            for term in set(tokenize(text)):
                df[term] += 1
                if term not in vocab:
                    vocab[term] = len(vocab)
        total = max(1, len(texts))
        self._vocab = vocab
        self._idf = [
            math.log((1.0 + total) / (1.0 + df.get(term, 0))) + 1.0
            for term in sorted(vocab, key=lambda t: vocab[t])
        ]
        self._fitted = True

    def embed(self, text: str) -> list[float]:
        """Embed one string into an L2-normalized TF-IDF vector.

        :param text: raw text (any asset field concatenation).
        :returns: dense vector over the fitted vocabulary; all-zero when no
            token is known (unknown terms contribute nothing, keeping vectors
            of later-registered assets stable).
        :raises ValueError: when called before ``fit``.
        """
        if not self._fitted:
            raise ValueError("LocalTfIdfEmbedder.embed requires fit() first")
        counts = Counter(tokenize(text))
        vector = [0.0] * len(self._vocab)
        for term, count in counts.items():
            idx = self._vocab.get(term)
            if idx is not None:
                vector[idx] = (1.0 + math.log(count)) * self._idf[idx]
        norm = math.sqrt(sum(v * v for v in vector))
        if norm > 0.0:
            vector = [v / norm for v in vector]
        return vector


class RemoteEmbeddingProvider(IEmbeddingProvider):
    """Timeout-guarded adapter around a remote (blocking) embedding callable."""

    def __init__(
        self,
        embed_fn: Callable[[str], list[float]],
        timeout_ms: float = 100.0,
        model_name: str = "remote-embedding-v1",
    ) -> None:
        """Wire the remote adapter.

        :param embed_fn: blocking ``text -> vector`` callable (HTTP client etc.).
        :param timeout_ms: hard per-call timeout; exceeding it raises
            :class:`VectorServiceTimeout` instead of blocking the retrieval path.
        :param model_name: identifier recorded on embedded assets.
        """
        if timeout_ms <= 0:
            raise ValueError(f"timeout_ms must be > 0, got {timeout_ms}")
        self._embed_fn = embed_fn
        self._timeout_s = timeout_ms / 1000.0
        self._model_name = model_name

    @property
    def model_name(self) -> str:
        """Stable identifier recorded on embedded assets."""
        return self._model_name

    def embed(self, text: str) -> list[float]:
        """Embed with the hard timeout guard.

        :param text: raw text.
        :returns: the remote vector.
        :raises VectorServiceTimeout: when the callable exceeds ``timeout_ms``.
        """
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="remote-embed")
        try:
            future = executor.submit(self._embed_fn, text)
            try:
                return future.result(timeout=self._timeout_s)
            except FuturesTimeoutError as exc:
                raise VectorServiceTimeout(
                    f"embedding backend exceeded {self._timeout_s * 1000:.0f}ms"
                ) from exc
        finally:
            # The timed-out worker keeps running to completion; never wait on it.
            executor.shutdown(wait=False)


@dataclass
class _Vector:
    """One stored embedding plus its stored norm (already normalized copy)."""

    vector: list[float]


def _normalize(vector: list[float]) -> list[float]:
    """L2-normalize a vector; the zero vector stays zero."""
    norm = math.sqrt(sum(v * v for v in vector))
    if norm <= 0.0:
        return list(vector)
    return [v / norm for v in vector]


class VectorIndex:
    """In-memory dense index with incremental upsert (visibility SLA ≤ 5 s).

    Upsert is synchronous and in-process, so a newly registered asset is
    searchable immediately; the 5 s SLA bounds the *pipeline* scheduling, not
    this structure. Cosine similarity over L2-normalized vectors is a dot
    product, so search is O(corpus × dim) — fine for registry-sized corpora.
    """

    def __init__(self) -> None:
        """Create an empty index."""
        self._vectors: dict[str, list[float]] = {}

    def __len__(self) -> int:
        """Number of indexed vectors."""
        return len(self._vectors)

    def upsert(self, tool_id: str, vector: list[float]) -> None:
        """Insert or replace one asset vector (stored normalized).

        :param tool_id: asset id.
        :param vector: raw embedding (any scale).
        """
        self._vectors[tool_id] = _normalize(vector)

    def delete(self, tool_id: str) -> None:
        """Remove one asset vector; unknown ids are a no-op.

        :param tool_id: asset id.
        """
        self._vectors.pop(tool_id, None)

    def search(self, query_vector: list[float], top_k: int) -> list[tuple[str, float]]:
        """Rank indexed vectors by cosine similarity.

        :param query_vector: raw query embedding (normalized internally).
        :param top_k: maximum results.
        :returns: ``(tool_id, cosine)`` pairs with cosine > 0, sorted by
            descending score, ties broken by tool id.
        """
        query = _normalize(query_vector)
        scored: list[tuple[str, float]] = []
        for tool_id, vector in self._vectors.items():
            score = sum(q * v for q, v in zip(query, vector))
            if score > 0.0:
                scored.append((tool_id, score))
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:top_k]


@dataclass(frozen=True)
class HybridConfig:
    """Deployment-tunable hybrid retrieval knobs."""

    #: RRF constant; 60 is the canonical value (Cormack et al.).
    rrf_k: int = 60
    #: Hard timeout of the vector tier; exceeding it degrades to BM25-only.
    vector_timeout_ms: float = 100.0
    #: Per-tier candidate depth fed into the fusion.
    tier_top_n: int = 20

    def __post_init__(self) -> None:
        """Fail loud on impossible configurations."""
        if self.rrf_k < 1:
            raise ValueError(f"rrf_k must be >= 1, got {self.rrf_k}")
        if self.vector_timeout_ms <= 0:
            raise ValueError(f"vector_timeout_ms must be > 0, got {self.vector_timeout_ms}")
        if self.tier_top_n < 1:
            raise ValueError(f"tier_top_n must be >= 1, got {self.tier_top_n}")


@dataclass(frozen=True)
class HybridResult:
    """Fused ranking plus the degradation report of one search."""

    #: ``(tool_id, rrf_score)`` sorted by descending score, ties by id.
    ranked: list[tuple[str, float]] = field(default_factory=list)
    #: True when the vector tier timed out or failed (BM25-only served).
    degraded: bool = False
    #: True when the vector tier contributed results.
    vector_used: bool = False


class HybridSearcher:
    """Parallel BM25 + dense recall with Reciprocal Rank Fusion.

    The vector tier is submitted to a helper thread *before* BM25 runs inline,
    so the two recalls overlap; the vector future is then collected under
    ``vector_timeout_ms``. Any vector-tier failure (timeout, embedder crash,
    empty index) degrades to the BM25 list — the searcher never raises.
    """

    def __init__(
        self,
        bm25: Bm25Index,
        vector: VectorIndex,
        embedder: IEmbeddingProvider,
        config: HybridConfig | None = None,
    ) -> None:
        """Wire the two tiers.

        :param bm25: keyword tier (already built over the pool).
        :param vector: dense tier.
        :param embedder: query embedder (local or remote adapter).
        :param config: fusion/timeout tunables.
        """
        self._bm25 = bm25
        self._vector = vector
        self._embedder = embedder
        self._config = config or HybridConfig()
        self._executor: ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()

    def search(self, query: str, top_k: int) -> HybridResult:
        """Fuse both tiers for one query.

        :param query: raw query text (intent + context entities).
        :param top_k: maximum fused results.
        :returns: :class:`HybridResult` with RRF-ranked ids and degradation flags.
        """
        config = self._config
        vector_future = self._submit_vector(query)
        try:
            bm25_hits = self._safe_bm25(query)
        finally:
            vector_hits, degraded = self._collect_vector(vector_future, config)
        scores: dict[str, float] = {}
        for tier in (bm25_hits, vector_hits):
            for rank, (tool_id, _score) in enumerate(tier):
                scores[tool_id] = scores.get(tool_id, 0.0) + 1.0 / (
                    config.rrf_k + rank + 1
                )
        ranked = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))[:top_k]
        return HybridResult(
            ranked=ranked,
            degraded=degraded,
            vector_used=not degraded and bool(vector_hits),
        )

    # -- internals ------------------------------------------------------------------

    def _executor_get(self) -> ThreadPoolExecutor:
        """Lazily create the shared helper-thread pool (one worker)."""
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="vector-tier"
                )
            return self._executor

    def _submit_vector(self, query: str) -> Future:
        """Start the vector tier on the helper thread (embed + search)."""
        return self._executor_get().submit(self._vector_tier, query)

    def _vector_tier(self, query: str) -> list[tuple[str, float]]:
        """Embed the query and search the dense index (runs off-thread)."""
        vector = self._embedder.embed(query)
        return self._vector.search(vector, self._config.tier_top_n)

    def _safe_bm25(self, query: str) -> list[tuple[str, float]]:
        """BM25 tier with exception containment (empty list on failure)."""
        try:
            return self._bm25.search(query, self._config.tier_top_n)
        except Exception:
            return []

    def _collect_vector(
        self, future: Future, config: HybridConfig
    ) -> tuple[list[tuple[str, float]], bool]:
        """Collect the vector tier under the timeout; degrade on any failure.

        :param future: the submitted vector-tier future.
        :param config: carries ``vector_timeout_ms``.
        :returns: ``(hits, degraded)`` — hits empty when degraded.
        """
        try:
            hits = future.result(timeout=config.vector_timeout_ms / 1000.0)
            return list(hits), False
        except (FuturesTimeoutError, Exception):  # noqa: BLE001 — Fail-Open by contract
            future.cancel()
            return [], True