"""Structural dedup weight calibration (Session 6, T3.3).

Sweeps the six group weights over the dataset_v1 simplex (0.05 step, 53130
points), simulates the Level-2 funnel per family (fresh store per family,
contract role order, unmerged entries registered, merged ones not), and
reports the Pareto frontier plus the selected operating point.

Speed note: per-pair group overlaps and the veto flag are weight-independent,
so they are computed once per family pair through the production scorer
(:func:`dedup.structural.structural_score`) and cached; the sweep itself is
pure dot-product arithmetic. The selected weight vector is then replayed
through the real scorer and the two paths are asserted to agree, so the
cached fast path can never silently diverge from production.

Run:  ``python benchmarks/calibrate_structural.py`` (writes
``benchmarks/calibration_report.json`` next to this file).
"""

from __future__ import annotations

import ast
import itertools
import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from dedup.structural import (  # noqa: E402
    GROUPS,
    StructuralConfig,
    canonicalize,
    features,
    overlap,
    structural_score,
)

THRESHOLD = 0.88
NGATE = 0.90
VGATE = 0.90
PENALTY = 0.5
ROLES_ORDER = ["canonical", "distractor", "exact", "rename", "semantic", "tweak"]
REPORT_PATH = PLUGIN_ROOT / "benchmarks" / "calibration_report.json"

#: Probe config used only to extract weight-independent pair facts (the
#: overlaps and the veto flag); its own score value is discarded.
_PROBE = StructuralConfig(threshold=THRESHOLD, ngate=NGATE, vgate=VGATE, penalty=PENALTY)


def _pair_facts(fa: dict, fb: dict) -> tuple[tuple[float, ...], bool]:
    """Cache the weight-independent facts of one pair through the real scorer."""
    sc = structural_score(fa, fb, _PROBE)
    return tuple(sc.overlaps[g] for g in GROUPS), sc.vetoed


def _dot(weights: dict[str, float], ovs: tuple[float, ...], vetoed: bool) -> float:
    """Replay the scorer's aggregate arithmetic under candidate weights."""
    base = sum(w * o for w, o in zip(weights.values(), ovs))
    return base - (PENALTY if vetoed else 0.0)


def simulate(
    weights: dict[str, float],
    samples: list[dict],
    feats: dict[str, dict],
    families: list[str],
    pair_cache: dict[str, dict[tuple[str, str], tuple[tuple[float, ...], bool]]],
    detail: list | None = None,
) -> tuple[bool, dict]:
    """Replay every family's funnel under ``weights``; return ok + stats.

    :param weights: candidate group weights (must sum to 1).
    :param samples: dataset_v1 samples.
    :param feats: precomputed feature groups per ``sample_id``.
    :param families: family ids to replay (each gets a fresh store).
    :param pair_cache: cached ``(ovs, vetoed)`` per ``(family, role, role)``.
    :param detail: optional sink collecting ``(family, role, score, merged, gt)``.
    :returns: feasibility (all 12 renames caught, zero distractor FPs) and
        the per-run statistics.
    """
    stats = {
        "sem_pass": 0,
        "sem_total": 0,
        "rename_pass": 0,
        "tweak_fp": 0,
        "distractor_fp": 0,
        "min_margin": 1.0,
    }
    for fam in families:
        fam_samples = sorted(
            [s for s in samples if s["family"] == fam and s["role"] in set(ROLES_ORDER)],
            key=lambda s: ROLES_ORDER.index(s["role"]),
        )
        cache = pair_cache[fam]
        store: list[str] = []
        for s in fam_samples:
            role = s["role"]
            if role == "exact":
                continue  # Level 1 catches identical code; Level 2 never sees it
            best_sim = 0.0
            for stored_role in store:
                ovs, vetoed = cache[(role, stored_role)]
                best_sim = max(best_sim, _dot(weights, ovs, vetoed))
            gt = s["ground_truth"]["is_duplicate"]
            merged = best_sim >= THRESHOLD
            if role == "rename":
                stats["rename_pass"] += 1 if merged else 0
            elif role == "semantic":
                stats["sem_total"] += 1
                stats["sem_pass"] += 1 if merged else 0
            elif role == "tweak" and merged:
                stats["tweak_fp"] += 1
            elif role == "distractor" and merged:
                stats["distractor_fp"] += 1
            if role in ("rename", "semantic"):
                stats["min_margin"] = min(stats["min_margin"], best_sim - THRESHOLD)
            elif role in ("tweak", "distractor"):
                stats["min_margin"] = min(stats["min_margin"], THRESHOLD - best_sim)
            if detail is not None:
                detail.append((fam, role, round(best_sim, 4), merged, gt))
            if not merged:
                store.append(role)
    ok = stats["rename_pass"] == 12 and stats["distractor_fp"] == 0
    return ok, stats


def _build_pair_cache(
    samples: list[dict], feats: dict[str, dict], families: list[str]
) -> dict[str, dict[tuple[str, str], tuple[tuple[float, ...], bool]]]:
    """Precompute ``(ovs, vetoed)`` for every role pair inside every family."""
    by_fam = {
        fam: {s["role"]: s["sample_id"] for s in samples if s["family"] == fam}
        for fam in families
    }
    cache: dict[str, dict[tuple[str, str], tuple[tuple[float, ...], bool]]] = {}
    for fam in families:
        roles = [r for r in ROLES_ORDER if r in by_fam[fam] and r != "exact"]
        cache[fam] = {}
        for cand in roles:
            for other in roles:
                if cand == other:
                    continue
                fa = feats[by_fam[fam][cand]]
                fb = feats[by_fam[fam][other]]
                cache[fam][(cand, other)] = _pair_facts(fa, fb)
    return cache


def main() -> None:
    from benchmarks.evaluate import evaluate_dedup, load_dataset

    samples = load_dataset()
    families = sorted({s["family"] for s in samples if s["role"] in set(ROLES_ORDER)})

    feats: dict[str, dict] = {}
    for s in samples:
        try:
            feats[s["sample_id"]] = features(canonicalize(s["code"]))
        except SyntaxError as exc:
            print(f"!! parse fail {s['sample_id']}: {exc}")
            feats[s["sample_id"]] = features(ast.Module(body=[], type_ignores=[]))

    pair_cache = _build_pair_cache(samples, feats, families)

    best = None
    frontier: dict[int, tuple] = {}
    step = 0.05
    levels = [round(i * step, 2) for i in range(0, 21)]  # 0 .. 1.00
    count = 0
    for combo in itertools.product(levels, repeat=len(GROUPS)):
        if abs(sum(combo) - 1.0) > 1e-9:
            continue
        count += 1
        weights = dict(zip(GROUPS, combo))
        ok, stats = simulate(weights, samples, feats, families, pair_cache)
        if not ok:
            continue
        key = stats["sem_pass"]
        cand = (-stats["tweak_fp"], stats["min_margin"])
        if key not in frontier or cand > frontier[key][0]:
            frontier[key] = (cand, weights, stats)
        rank = (stats["sem_pass"], -stats["tweak_fp"], stats["min_margin"])
        if best is None or rank > best[0]:
            best = (rank, weights, stats)

    print(f"tested {count} weight vectors")
    print("-- Pareto frontier (sem_pass -> best tweak_fp) --")
    for key in sorted(frontier, reverse=True):
        cand, wts, stats = frontier[key]
        print(
            f"sem_pass={key:>2} tweak_fp={-cand[0]} margin={cand[1]:.3f} "
            f"weights={json.dumps(wts)}"
        )
    if best is None:
        print("NO FEASIBLE WEIGHTING FOUND")
        raise SystemExit(1)

    rank, weights, stats = best
    print(
        f"\nBEST: {json.dumps(weights)} sem_pass={stats['sem_pass']}/12 "
        f"tweak_fp={stats['tweak_fp']} margin={stats['min_margin']:.3f}"
    )

    # Replay the selected vector through the REAL scorer and assert the
    # cached fast path agrees (guards against silent formula drift). The
    # cached simulate path compares each candidate against every stored role;
    # the per-pair check below is the authoritative agreement guard.
    detail: list = []
    simulate(weights, samples, feats, families, pair_cache, detail)
    by_fam = {
        fam: {s["role"]: s["sample_id"] for s in samples if s["family"] == fam}
        for fam in families
    }
    mismatches = 0
    for fam, role, sim, merged, gt in detail:
        mark = "OK " if merged == gt else "BAD"
        print(f"{mark} {fam:<24} {role:<10} {sim:.3f}")
    # Per-pair agreement: cached dot product vs the production scorer.
    for fam in families:
        for (cand, other), (ovs, vetoed) in pair_cache[fam].items():
            cached = _dot(weights, ovs, vetoed)
            real = structural_score(
                feats[by_fam[fam][cand]],
                feats[by_fam[fam][other]],
                StructuralConfig(weights=weights, threshold=THRESHOLD, ngate=NGATE,
                                 vgate=VGATE, penalty=PENALTY),
            ).score
            if abs(cached - real) > 1e-9:
                mismatches += 1
                print(f"!! divergence {fam} {cand}/{other}: cached={cached:.4f} real={real:.4f}")
    if mismatches:
        raise SystemExit(f"calibration fast path diverges from production scorer ({mismatches} pairs)")
    print("agreement: cached fast path == production scorer (all pairs)")

    group_overlaps: dict[str, dict] = {}
    print("\n-- group overlaps (canonical vs role) --")
    for fam in families:
        for role in ("semantic", "tweak", "distractor"):
            fa = feats[by_fam[fam]["canonical"]]
            fb = feats[by_fam[fam][role]]
            ovs = {g: round(overlap(fa[g], fb[g]), 3) for g in GROUPS}
            group_overlaps[f"{fam}/{role}"] = ovs
            print(f"{fam:<24} {role:<10} {ovs}")

    gate = evaluate_dedup(samples)
    report = {
        "dataset": "dataset_v1 (100 samples, 12 families x roles)",
        "scoring": {
            "weights": weights,
            "threshold": THRESHOLD,
            "ngate": NGATE,
            "vgate": VGATE,
            "penalty": PENALTY,
            "groups": list(GROUPS),
        },
        "sweep": {"vectors_tested": count, "feasible": len(frontier)},
        "pareto_frontier": [
            {
                "sem_pass": key,
                "tweak_fp": -frontier[key][0][0],
                "min_margin": round(frontier[key][0][1], 4),
                "weights": frontier[key][1],
            }
            for key in sorted(frontier, reverse=True)
        ],
        "selected": {
            "weights": weights,
            "sem_pass": stats["sem_pass"],
            "sem_total": stats["sem_total"],
            "rename_pass": stats["rename_pass"],
            "tweak_fp": stats["tweak_fp"],
            "distractor_fp": stats["distractor_fp"],
            "min_margin": round(stats["min_margin"], 4),
        },
        "per_family_detail": [
            {"family": fam, "role": role, "best_score": sim, "merged": merged,
             "ground_truth_duplicate": gt}
            for fam, role, sim, merged, gt in detail
        ],
        "group_overlaps_canonical_vs_role": group_overlaps,
        "benchmark_gate": gate,
    }
    REPORT_PATH.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"\nreport written: {REPORT_PATH}")
    print(
        f"gate: recall={gate['recall']:.3f} (>=0.90)  "
        f"fp_rate={gate['fp_rate']:.3f} (<=0.05)  "
        f"caught={gate['caught_dup']}/{gate['expected_dup']}"
    )


if __name__ == "__main__":
    main()