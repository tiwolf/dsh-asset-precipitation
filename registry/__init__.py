"""Session 4+ registry tier: stores, retrieval indexes, hybrid search, reranking.

Implemented: ``bm25.py`` (T4.3a field-weighted inverted index),
``asset_store.py`` (T4.1 SQLite backend + PostgreSQL skeleton),
``snapshot_store.py`` (T4.2 local + S3-compatible backends),
``hybrid_search.py`` (T4.3b TF-IDF vector tier + RRF fusion),
``reranker.py`` (T4.4 multi-dimensional ranking with exploration slots),
``smoke_store.py`` (T7.3 latest-sandbox-smoke persistence for the dashboard).
"""

from registry.asset_store import PostgresAssetStore, SqliteAssetStore
from registry.bm25 import Bm25Config, Bm25Index, status_factor, tokenize
from registry.hybrid_search import (
    HybridConfig,
    HybridResult,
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
    RerankedTool,
    bayesian_success_rate,
)
from registry.snapshot_store import LocalSnapshotStore, S3SnapshotStore
from registry.smoke_store import SqliteSmokeReportStore

__all__ = [
    "Bm25Config",
    "Bm25Index",
    "HybridConfig",
    "HybridResult",
    "HybridSearcher",
    "LocalSnapshotStore",
    "LocalTfIdfEmbedder",
    "PostgresAssetStore",
    "RerankConfig",
    "RerankItem",
    "Reranker",
    "RerankedTool",
    "S3SnapshotStore",
    "SqliteAssetStore",
    "SqliteSmokeReportStore",
    "RemoteEmbeddingProvider",
    "VectorIndex",
    "VectorServiceTimeout",
    "bayesian_success_rate",
    "status_factor",
    "tokenize",
]
