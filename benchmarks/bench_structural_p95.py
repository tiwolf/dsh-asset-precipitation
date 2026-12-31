"""P95 latency benchmark: Level-2 structural comparison at 10K-asset scale.

T3.2 requirement (PHASE2_PHASE3_PROMPTS.md Session 6): on a ten-thousand-scale
registry a single structural comparison must stay under **P95 < 150ms**. The
script seeds a synthetic registry of ``REGISTRY_SIZE`` canonical signatures
(via :meth:`StructuralDeduplicator.register_signature`), then times
``evaluate`` on ``QUERIES`` near-duplicate and unrelated candidates through
the LSH banding path (registry above ``lsh_floor``) and reports P50/P95/P99/max.

Run: ``python benchmarks/bench_structural_p95.py`` (exit 0 when P95 < 150ms).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.baseline_stubs import build_tool_asset
from core.models import DedupAction
from dedup.structural import StructuralDeduplicator, cfg_signature_of

REGISTRY_SIZE = 10_000
QUERIES = 400
P95_BUDGET_MS = 150.0


def _code(i: int) -> str:
    """One synthetic tool body; constants vary mildly across variants."""
    return (
        f"def tool_{i}(records, limit):\n"
        f"    total = {i % 7}\n"
        f"    for rec in records:\n"
        f"        total += int(rec['value']) * {i % 3 + 1}\n"
        f"        if total > limit:\n"
        f"            break\n"
        f"    return [total, len(records)]\n"
    )


def _odd_code(q: int) -> str:
    """A structurally distinct body (comprehension form, no loop).

    ``q`` also varies a body constant so each odd query is a genuinely
    distinct tool: the function name alone is normalized away, which would
    collapse all variants into one signature. The distinct constants make
    each odd query a targeted-edit candidate that the veto rejects, so the
    create path runs under load too.
    """
    return (
        f"def tool_odd{q}(records):\n"
        f"    values = [int(r['value']) * {q} for r in records]\n"
        f"    return max(values)\n"
    )


def _asset(tool_id: str, code: str):
    """Build a draft asset carrying the structural signature of ``code``."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace="team_bench/proj_bench",
        name="bench_tool",
        version="0.1.0",
        summary="A benchmark helper.",
        code=code,
    )
    sig = cfg_signature_of(code)
    return asset.model_copy(
        update={"artifact": asset.artifact.model_copy(update={"cfg_signature": sig})}
    )


def main() -> int:
    dedup = StructuralDeduplicator()

    t0 = time.perf_counter()
    for i in range(REGISTRY_SIZE):
        dedup.register_signature(f"ast_b{i}", "0.1.0", cfg_signature_of(_code(i)))
    seed_s = time.perf_counter() - t0
    print(f"seeded {REGISTRY_SIZE} signatures in {seed_s:.1f}s")

    latencies: list[float] = []
    merges = 0
    for q in range(QUERIES):
        # Even queries: near-duplicates of registry entries (merge expected);
        # odd queries: a different skeleton (create expected), so both
        # decision paths are exercised under the banding load.
        code = _code(q // 2) if q % 2 == 0 else _odd_code(q)
        asset = _asset(f"ast_q{q}", code)
        t = time.perf_counter()
        decision = dedup.evaluate(asset)
        latencies.append((time.perf_counter() - t) * 1000.0)
        if decision.action is DedupAction.ACTION_CANDIDATE_MERGE:
            merges += 1

    latencies.sort()

    def pct(p: float) -> float:
        idx = min(len(latencies) - 1, max(0, int(round(p / 100.0 * len(latencies))) - 1))
        return latencies[idx]

    p50, p95, p99 = pct(50), pct(95), pct(99)
    print(f"queries: {QUERIES}  merges: {merges}")
    print(
        f"P50 {p50:.2f}ms  P95 {p95:.2f}ms  P99 {p99:.2f}ms  "
        f"max {latencies[-1]:.2f}ms"
    )
    ok = p95 < P95_BUDGET_MS
    print(f"{'PASS' if ok else 'FAIL'}: P95 {p95:.2f}ms vs budget {P95_BUDGET_MS}ms")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())