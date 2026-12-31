"""P95 latency bench for the hybrid retrieval tier (Session 7, T4.3b).

Seeds a 1,000-asset registry (template vocabulary keeps the TF-IDF dimension
registry-sized, as real precipitated pools are), then measures 400 fused
queries through ``HybridSearcher.search`` — BM25 + vector recall, RRF fusion,
and the degradation guard included. Budget: P95 < 150 ms per query with the
vector tier healthy (``degraded`` must stay False throughout).
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks.baseline_stubs import build_tool_asset  # noqa: E402
from core.models import ToolAsset  # noqa: E402
from registry.bm25 import Bm25Config, Bm25Index  # noqa: E402
from registry.hybrid_search import (  # noqa: E402
    HybridConfig,
    HybridSearcher,
    LocalTfIdfEmbedder,
    VectorIndex,
)

REGISTRY_SIZE = 1000
QUERY_COUNT = 400
TOP_K = 10
P95_BUDGET_MS = 150.0

#: Closed domain vocabulary — real registries reuse a bounded term space,
#: which also keeps the dense dimension registry-sized.
TERMS = [
    "csv", "json", "xml", "parse", "export", "import", "filter", "aggregate",
    "group", "sort", "merge", "split", "join", "validate", "normalize",
    "encode", "decode", "compress", "hash", "sign", "fetch", "http", "post",
    "upload", "download", "render", "plot", "chart", "notify", "schedule",
    "retry", "batch", "stream", "cache", "index", "search", "rank", "summarize",
]


def build_registry() -> list[ToolAsset]:
    """Build the synthetic 1,000-asset registry (deterministic seed)."""
    rng = random.Random(20261229)
    assets: list[ToolAsset] = []
    for i in range(REGISTRY_SIZE):
        picked = rng.sample(TERMS, 4)
        name = f"{picked[0]}_{picked[1]}_tool"
        summary = (
            f"{' '.join(picked)} processing pipeline step for batch and "
            f"stream workloads ({picked[2]} plus {picked[3]})."
        )
        assets.append(
            build_tool_asset(
                tool_id=f"ast_hyb_{i:04d}",
                namespace="team_bench/proj_hybrid",
                name=name,
                version="1.0.0",
                summary=summary,
                code=f"def tool_{i}(*args, **kwargs):\n    return {i}\n",
                tags=[picked[0], picked[1]],
            )
        )
    return assets


def build_queries() -> list[str]:
    """Build 400 deterministic queries over the same term space."""
    rng = random.Random(777)
    queries: list[str] = []
    for _ in range(QUERY_COUNT):
        span = rng.randint(2, 4)
        queries.append(" ".join(rng.sample(TERMS, span)))
    return queries


def main() -> None:
    """Seed the tier, measure 400 fused queries, report the P95 verdict."""
    assets = build_registry()
    texts = [
        f"{a.name} {a.contract.summary} {' '.join(a.classification.tags)}"
        for a in assets
    ]
    embedder = LocalTfIdfEmbedder()
    started = time.perf_counter()
    embedder.fit(texts)
    vector = VectorIndex()
    for asset, text in zip(assets, texts):
        vector.upsert(asset.tool_id, embedder.embed(text))
    bm25 = Bm25Index(config=Bm25Config())
    bm25.build(assets)
    searcher = HybridSearcher(bm25, vector, embedder, HybridConfig())
    seed_s = time.perf_counter() - started

    queries = build_queries()
    times_ms: list[float] = []
    degraded_count = 0
    for query in queries:
        started = time.perf_counter()
        result = searcher.search(query, top_k=TOP_K)
        times_ms.append((time.perf_counter() - started) * 1000.0)
        if result.degraded:
            degraded_count += 1
    times_ms.sort()

    def pct(p: float) -> float:
        idx = min(len(times_ms) - 1, int(len(times_ms) * p))
        return times_ms[idx]

    print("=" * 64)
    print("Hybrid retrieval P95 bench (1000 assets, 400 queries)")
    print("=" * 64)
    print(f"seed:            {seed_s:.2f}s (fit + embed + index build)")
    print(f"P50:             {pct(0.50):.2f}ms")
    print(f"P95:             {pct(0.95):.2f}ms   (budget {P95_BUDGET_MS:.0f}ms)")
    print(f"P99:             {pct(0.99):.2f}ms")
    print(f"max:             {times_ms[-1]:.2f}ms")
    print(f"degraded queries: {degraded_count}/{QUERY_COUNT}")
    ok = pct(0.95) < P95_BUDGET_MS and degraded_count == 0
    print(f"{'PASS' if ok else 'FAIL'}: P95 < {P95_BUDGET_MS:.0f}ms, no degradation")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()