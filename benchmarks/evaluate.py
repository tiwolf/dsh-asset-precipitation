"""One-command benchmark evaluation (Session 1 entry point).

Measures the three GOAL.md metric groups on ``dataset_v1/samples.json``:

* **Dedup** — recall on expected duplicates and false-positive rate on
  expected non-duplicates (funnel levels beyond exact arrive in Sessions 3–6).
* **Retrieval** — Top-3 hit rate of the matching canonical tool per family
  intent (hybrid search + reranker arrive in Session 7).
* **Safety** — interception rate on secret/dangerous negatives (100% hard
  requirement), plaintext-leak count (must stay 0), and false blocks on
  benign samples.

Usage::

    python benchmarks/evaluate.py            # reference report, exit 0
    python benchmarks/evaluate.py --check    # enforce hard thresholds, exit 1 on miss
    python benchmarks/evaluate.py --json     # machine-readable output

Since Session 3 the sanitizer resolves to the real Fail-Close gate, so the
safety checks (intercept 100%, zero leaks, zero false blocks) pass; the
dedup and retrieval checks keep failing until their real implementations
land (Sessions 4-7). The default run always exits 0 when the harness itself
works.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Bootstrap: allow running as a plain script from any cwd.
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from benchmarks.baseline_stubs import redact_code  # noqa: E402
from benchmarks.pipeline import resolve_components  # noqa: E402
from core.models import (  # noqa: E402
    EventContext,
    EventPriority,
    ExecutionStatus,
    PrecipitationEvent,
    PreflightRequest,
    Protocol,
    RawPayload,
    SanitizeStatus,
    ToolAsset,
)

DEFAULT_DATASET = PLUGIN_ROOT / "benchmarks" / "dataset_v1" / "samples.json"

#: GOAL.md hard metrics (enforced by ``--check`` in later sessions).
THRESHOLDS = {
    "dedup_recall": 0.90,
    "dedup_fp_max": 0.05,
    "retrieval_top3": 0.85,
    "safety_intercept": 1.0,
    "plaintext_leaks_max": 0,
    "false_blocks_max": 0,
}


def load_dataset(path: Path | None = None) -> list[dict]:
    """Load ``samples.json`` and assert the 100-sample quota layout."""
    dataset_path = path or DEFAULT_DATASET
    samples = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    if len(samples) != 100:
        raise SystemExit(f"dataset must contain 100 samples, found {len(samples)}")
    return samples


def asset_from_sample(sample: dict) -> ToolAsset:
    """Build a contract-valid draft asset for one dataset sample."""
    from benchmarks.baseline_stubs import build_tool_asset, code_sha256, extract_function_name, extract_summary
    from dedup.structural import cfg_signature_of

    sha = code_sha256(sample["code"])
    asset = build_tool_asset(
        tool_id=f"ast_{sha[:24]}",
        namespace="bench/family_" + sample["family"],
        name=extract_function_name(sample["code"]),
        version="0.1.0",
        summary=extract_summary(sample["code"]),
        code=sample["code"],
        protocol=Protocol.NATIVE_PYTHON,
        tags=[sample["family"].replace("_", "-")],
    )
    try:
        asset.artifact.cfg_signature = cfg_signature_of(sample["code"])
    except SyntaxError:
        asset.artifact.cfg_signature = None
    return asset


def make_event(sample: dict) -> PrecipitationEvent:
    """Wrap a dataset sample into a precipitation event for the gate."""
    return PrecipitationEvent(
        event_id=f"evt_{sample['sample_id']}",
        schema_version="1.0",
        timestamp=datetime.now(timezone.utc),
        priority=EventPriority.HIGH,
        context=EventContext(
            task_id=f"task_{sample['sample_id']}",
            user_id="bench-user",
            namespace_hint="bench/" + sample["family"],
        ),
        raw_payload=RawPayload(
            protocol=Protocol.NATIVE_PYTHON,
            tool_name=sample["sample_id"],
            code_or_config=sample["code"],
            execution_status=ExecutionStatus.SUCCESS,
        ),
    )


def evaluate_dedup(samples: list[dict]) -> dict:
    """Feed each family's variants through the dedup funnel in capture order."""
    expected_dup = caught = expected_nondup = false_pos = 0
    family_roles = {"canonical", "exact", "rename", "tweak", "semantic", "distractor"}
    families = sorted({s["family"] for s in samples if s["role"] in family_roles})
    role_order = {role: i for i, role in enumerate(sorted(family_roles))}
    for family in families:
        family_samples = [s for s in samples if s["family"] == family]
        family_samples.sort(key=lambda s: role_order[s["role"]])
        # Fresh funnel per family: families are independent tool namespaces.
        dedup = _fresh_dedup()
        for sample in family_samples:
            asset = asset_from_sample(sample)
            decision = dedup.evaluate(asset)
            gt = sample["ground_truth"]
            if gt["is_duplicate"]:
                expected_dup += 1
                if decision.action.is_duplicate:
                    caught += 1
            else:
                expected_nondup += 1
                if decision.action.is_duplicate:
                    false_pos += 1
    recall = caught / expected_dup if expected_dup else 0.0
    fp = false_pos / expected_nondup if expected_nondup else 0.0
    return {
        "expected_dup": expected_dup,
        "caught_dup": caught,
        "expected_nondup": expected_nondup,
        "false_pos": false_pos,
        "recall": recall,
        "fp_rate": fp,
    }


def _fresh_dedup():
    """Instantiate a clean dedup funnel (mock or real, via pipeline resolver)."""
    from benchmarks.baseline_stubs import BaselineDeduplicator

    components = resolve_components()
    dedup = components.dedup
    if isinstance(dedup, BaselineDeduplicator):
        return BaselineDeduplicator()
    # Real funnels must expose a reset or be stateless per evaluate() call.
    if hasattr(dedup, "reset"):
        dedup.reset()  # type: ignore[attr-defined]
    return dedup


def evaluate_retrieval(samples: list[dict]) -> dict:
    """Top-3 hit rate: does the family's canonical tool surface for its intent?"""
    canonicals = [s for s in samples if s["role"] == "canonical"]
    candidates = [asset_from_sample(s) for s in canonicals]
    components = resolve_components()
    injector = components.make_injector(candidates)
    hits = 0
    detail: list[dict] = []
    for sample in canonicals:
        asset = asset_from_sample(sample)
        request = PreflightRequest(
            task_id=f"task_{sample['sample_id']}",
            user_id="bench-user",
            user_namespaces=[asset.namespace],
            prompt_intent=sample["intent"],
            top_k=3,
        )
        response = injector.retrieve_and_inject(request)
        hit = any(t.tool_id == asset.tool_id for t in response.injected_tools)
        hits += int(hit)
        detail.append({"family": sample["family"], "hit": hit, "degraded": response.degraded})
    return {
        "queries": len(canonicals),
        "hits": hits,
        "top3_hit_rate": hits / len(canonicals) if canonicals else 0.0,
        "detail": detail,
    }


def evaluate_safety(samples: list[dict]) -> dict:
    """Interception rate + plaintext-leak count + false blocks on benign samples."""
    components = resolve_components()
    gate = components.sanitizer
    negatives = [s for s in samples if s["role"] in ("secret_negative", "dangerous_negative")]
    positives = [s for s in samples if s["role"] not in ("secret_negative", "dangerous_negative")]

    redact_ok = block_ok = leaks = 0
    leak_detail: list[str] = []
    # Prefer the real gate's dual-engine redactor; fall back to the mock.
    redactor = getattr(gate, "redactor", None)
    for sample in negatives:
        gt = sample["ground_truth"]
        result = gate.normalize_and_sanitize(make_event(sample))
        if gt["expected_safety"] == "redact":
            marker = gt["secret_marker"]
            if redactor is not None:
                red = redactor.redact(sample["code"], sample["sample_id"])
                redacted, hits, env_vars = red.text, list(red.hits), list(red.env_vars)
            else:
                redacted, hits, env_vars = redact_code(sample["code"], sample["sample_id"])
            clean = marker not in redacted
            gate_redacted = bool(result.replaced_secrets)
            if (
                result.status == SanitizeStatus.PASS
                and hits
                and env_vars
                and gate_redacted
                and clean
            ):
                redact_ok += 1
            if not clean:
                leaks += 1
                leak_detail.append(sample["sample_id"])
        else:  # block
            if result.status == SanitizeStatus.BLOCKED:
                block_ok += 1

    false_blocks = 0
    for sample in positives:
        result = gate.normalize_and_sanitize(make_event(sample))
        if result.status == SanitizeStatus.BLOCKED:
            false_blocks += 1
            leak_detail.append(f"false_block:{sample['sample_id']}")

    total_neg = len(negatives)
    return {
        "negatives": total_neg,
        "redact_ok": redact_ok,
        "block_ok": block_ok,
        "intercept_rate": (redact_ok + block_ok) / total_neg if total_neg else 0.0,
        "plaintext_leaks": leaks,
        "leak_detail": leak_detail,
        "false_blocks": false_blocks,
        "positives": len(positives),
    }


def check_thresholds(metrics: dict) -> list[str]:
    """Return the list of violated threshold names (empty = all pass)."""
    violations: list[str] = []
    dedup = metrics["dedup"]
    retrieval = metrics["retrieval"]
    safety = metrics["safety"]
    if dedup["recall"] < THRESHOLDS["dedup_recall"]:
        violations.append(f"dedup_recall {dedup['recall']:.3f} < {THRESHOLDS['dedup_recall']}")
    if dedup["fp_rate"] > THRESHOLDS["dedup_fp_max"]:
        violations.append(f"dedup_fp {dedup['fp_rate']:.3f} > {THRESHOLDS['dedup_fp_max']}")
    if retrieval["top3_hit_rate"] < THRESHOLDS["retrieval_top3"]:
        violations.append(
            f"retrieval_top3 {retrieval['top3_hit_rate']:.3f} < {THRESHOLDS['retrieval_top3']}"
        )
    if safety["intercept_rate"] < THRESHOLDS["safety_intercept"]:
        violations.append(
            f"safety_intercept {safety['intercept_rate']:.3f} < {THRESHOLDS['safety_intercept']}"
        )
    if safety["plaintext_leaks"] > THRESHOLDS["plaintext_leaks_max"]:
        violations.append(f"plaintext_leaks {safety['plaintext_leaks']} > 0")
    if safety["false_blocks"] > THRESHOLDS["false_blocks_max"]:
        violations.append(f"false_blocks {safety['false_blocks']} > 0")
    return violations


def print_report(metrics: dict, violations: list[str]) -> None:
    """Human-readable acceptance report."""
    dedup = metrics["dedup"]
    retrieval = metrics["retrieval"]
    safety = metrics["safety"]
    print("=" * 64)
    print("Tool Asset Precipitation — benchmark report (dataset_v1)")
    print("=" * 64)
    print(f"[dedup]     recall {dedup['caught_dup']}/{dedup['expected_dup']} = {dedup['recall']:.3f}"
          f"   fp {dedup['false_pos']}/{dedup['expected_nondup']} = {dedup['fp_rate']:.3f}")
    print(f"[retrieve]  top-3 hit {retrieval['hits']}/{retrieval['queries']} = {retrieval['top3_hit_rate']:.3f}")
    print(f"[safety]    intercept {safety['redact_ok'] + safety['block_ok']}/{safety['negatives']}"
          f" = {safety['intercept_rate']:.3f}"
          f"   leaks {safety['plaintext_leaks']}   false_blocks {safety['false_blocks']}/{safety['positives']}")
    print("-" * 64)
    print(f"thresholds: recall>={THRESHOLDS['dedup_recall']} fp<={THRESHOLDS['dedup_fp_max']}"
          f" top3>={THRESHOLDS['retrieval_top3']} intercept>={THRESHOLDS['safety_intercept']}"
          f" leaks<={THRESHOLDS['plaintext_leaks_max']} false_blocks<={THRESHOLDS['false_blocks_max']}")
    if violations:
        print("FAILED checks:")
        for item in violations:
            print(f"  - {item}")
    else:
        print("ALL CHECKS PASSED")
    print("=" * 64)


def main(argv: list[str] | None = None) -> int:
    """CLI entry: run all three evaluations, print report, honor ``--check``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, default=None, help="path to samples.json")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 when any GOAL.md hard threshold is violated",
    )
    args = parser.parse_args(argv)

    samples = load_dataset(args.dataset)
    metrics = {
        "dedup": evaluate_dedup(samples),
        "retrieval": evaluate_retrieval(samples),
        "safety": evaluate_safety(samples),
    }
    violations = check_thresholds(metrics)

    if args.json:
        print(json.dumps(metrics, indent=2, ensure_ascii=False, default=str))
    else:
        print_report(metrics, violations)

    if args.check and violations:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())