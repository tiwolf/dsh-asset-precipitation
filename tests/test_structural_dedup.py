"""Structural dedup tests (Session 6, T3.2 CFG level + funnel wiring).

Covers the canonicalization invariants (docstrings, parameter names, local
names, sugar spellings R1/R5/R14/R15/R17 must not change the signature),
the feature-group extraction, the weighted-overlap scorer with its
targeted-behavior-edit veto, the Level-2 decision routes (merge / create /
no-signature / fail-safe), endpoint-kind signatures (http_wrapper /
mcp_tool) with cross-kind isolation, the LSH prefilter path, the funnel
router's short-circuit order, the reserved semantic slot, T3.4 namespace
naming-conflict governance with per-level error containment, config
validation, and the dataset_v1 benchmark gate (Recall >= 90%, FP <= 5%).
"""

from __future__ import annotations

import json

import pytest

from benchmarks.baseline_stubs import build_tool_asset
from core.models import (
    DedupAction,
    DeduplicationDecision,
    Protocol,
    ToolAsset,
    ToolClassification,
)
from dedup.structural import (
    DEFAULT_WEIGHTS,
    StructuralConfig,
    StructuralDeduplicator,
    canonicalize,
    cfg_signature_of,
    decode_endpoint_signature,
    endpoint_score,
    endpoint_signature_of,
    features,
    lsh_band_keys,
    overlap,
    structural_score,
)
from dedup.router import FunnelRouter

CODE_A = """def process(records):
    total = 0
    for rec in records:
        total += int(rec["value"])
    return total / len(records)
"""

CODE_RENAME = """def process(rows):
    sum_ = 0
    for item in rows:
        sum_ += int(item["value"])
    return sum_ / len(rows)
"""

CODE_TWEAK = """def process(records):
    total = 1
    for rec in records:
        total += int(rec["value"])
    return total / len(records)
"""

CODE_DISTRACTOR = """def process(records):
    values = [int(r["value"]) for r in records]
    return max(values)
"""


def struct_asset(tool_id: str, code: str) -> ToolAsset:
    """Build a draft asset carrying the structural signature of ``code``."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace="team_demo/proj_demo",
        name="helper",
        version="0.1.0",
        summary="A tiny arithmetic helper.",
        code=code,
    )
    sig = cfg_signature_of(code)
    return asset.model_copy(
        update={"artifact": asset.artifact.model_copy(update={"cfg_signature": sig})}
    )


# -- canonicalization invariants ------------------------------------------------


def test_docstring_change_keeps_signature():
    a = 'def f(x):\n    """First doc."""\n    return x + 1\n'
    b = 'def f(x):\n    """Completely different doc."""\n    return x + 1\n'
    assert cfg_signature_of(a) == cfg_signature_of(b)


def test_parameter_rename_keeps_signature():
    a = "def f(alpha, beta):\n    return alpha + beta\n"
    b = "def f(x, y):\n    return x + y\n"
    assert cfg_signature_of(a) == cfg_signature_of(b)


def test_local_rename_keeps_signature():
    a = "def f(xs):\n    total = 0\n    for x in xs:\n        total += x\n    return total\n"
    b = "def f(xs):\n    acc = 0\n    for item in xs:\n        acc += item\n    return acc\n"
    assert cfg_signature_of(a) == cfg_signature_of(b)


def test_sugar_rules_keep_signature():
    # R1: x * x == x ** 2
    assert cfg_signature_of("def f(x):\n    return x * x\n") == cfg_signature_of(
        "def f(x):\n    return x ** 2\n"
    )
    # R5: x == "" == not x
    assert cfg_signature_of('def f(x):\n    if x == "":\n        return 1\n') == cfg_signature_of(
        "def f(x):\n    if not x:\n        return 1\n"
    )
    # R14: append loop == list comprehension
    assert cfg_signature_of(
        "def f(items):\n    out = []\n    for t in items:\n        out.append(t.strip())\n    return out\n"
    ) == cfg_signature_of(
        "def f(items):\n    out = [t.strip() for t in items]\n    return out\n"
    )
    # R15: while-index loop == for-range loop
    assert cfg_signature_of(
        "def f(items):\n    i = 0\n    while i < len(items):\n        print(items[i])\n        i += 1\n"
    ) == cfg_signature_of(
        "def f(items):\n    for i in range(0, len(items), 1):\n        print(items[i])\n"
    )
    # R17/R13: f-string == concatenation with str() elided
    assert cfg_signature_of('def f(n, v):\n    return f"{n}={v}"\n') == cfg_signature_of(
        'def f(n, v):\n    return n + "=" + str(v)\n'
    )


def test_syntax_error_propagates():
    with pytest.raises(SyntaxError):
        cfg_signature_of("def broken(:\n")


# -- feature extraction ---------------------------------------------------------


def test_features_counts_groups():
    groups = features(canonicalize("def f(xs):\n    return [int(x) for x in xs]\n"))
    assert groups["n"]["FunctionDef"] == 1
    assert groups["n"]["ListComp"] == 1
    assert groups["d"]["ListComp"] == 1
    assert groups["c"]["int/1+0"] == 1
    assert groups["p"]["p0"] == 1


def test_features_excludes_subscript_and_dict_key_constants():
    # R11: subscript bounds and dict keys are internal naming, not behavior.
    groups = features(canonicalize('def f(d, i):\n    return d["key"][1:3]\n'))
    assert not groups["k"]
    # String VALUES (separators, methods) stay counted.
    groups2 = features(canonicalize('def f(x):\n    return x.split(",")\n'))
    assert groups2["k"]["str:','"] == 1


def test_overlap_boundaries():
    from collections import Counter

    a = Counter({"x": 2, "y": 1})
    assert overlap(a, Counter(a)) == 1.0
    assert overlap(a, Counter({"z": 5})) == 0.0
    assert overlap(Counter(), Counter()) == 1.0


# -- scoring + veto -------------------------------------------------------------


def test_veto_fires_on_targeted_edit():
    fa = features(canonicalize(CODE_A))
    fb = features(canonicalize(CODE_TWEAK))
    sc = structural_score(fa, fb, StructuralConfig())
    assert sc.overlaps["n"] >= 0.90  # same skeleton
    assert sc.vetoed  # constant change is a targeted behavioral edit
    assert sc.score < 0.88


def test_no_veto_on_semantic_restructure():
    fa = features(canonicalize(CODE_A))
    fb = features(
        canonicalize(
            "def process(records):\n"
            "    return sum(int(r[\"value\"]) for r in records) / len(records)\n"
        )
    )
    sc = structural_score(fa, fb, StructuralConfig())
    assert not sc.vetoed  # n drops below the gate: restructure, not a targeted edit


def test_rename_pair_scores_one():
    fa = features(canonicalize(CODE_A))
    fb = features(canonicalize(CODE_RENAME))
    assert structural_score(fa, fb, StructuralConfig()).score == 1.0


# -- Level-2 decisions ----------------------------------------------------------


def test_dedup_merges_rename_variant():
    dedup = StructuralDeduplicator()
    assert dedup.evaluate(struct_asset("ast_c", CODE_A)).action is DedupAction.ACTION_CREATE_NEW
    decision = dedup.evaluate(struct_asset("ast_rn", CODE_RENAME))
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE
    assert decision.level == 2
    assert decision.matched_tool_id == "ast_c"
    assert decision.score is not None and decision.score >= 0.88


def test_dedup_rejects_distractor():
    dedup = StructuralDeduplicator()
    dedup.evaluate(struct_asset("ast_c", CODE_A))
    decision = dedup.evaluate(struct_asset("ast_d", CODE_DISTRACTOR))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert decision.matched_tool_id is None


def test_dedup_rejects_targeted_tweak():
    dedup = StructuralDeduplicator()
    dedup.evaluate(struct_asset("ast_c", CODE_A))
    decision = dedup.evaluate(struct_asset("ast_tw", CODE_TWEAK))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "veto" in (decision.reason or "")


def test_dedup_without_signature_creates_new():
    dedup = StructuralDeduplicator()
    asset = build_tool_asset(
        tool_id="ast_nosig",
        namespace="team_demo/proj_demo",
        name="helper",
        version="0.1.0",
        summary="A tiny arithmetic helper.",
        code=CODE_A,
    )
    assert asset.artifact.cfg_signature is None
    decision = dedup.evaluate(asset)
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert decision.level == 2
    assert "cfg_signature" in (decision.reason or "")


def test_dedup_broken_signature_fails_safe():
    dedup = StructuralDeduplicator()
    asset = struct_asset("ast_bad", CODE_A).model_copy(
        update={"artifact": struct_asset("ast_bad", CODE_A).artifact.model_copy(update={"cfg_signature": "not-json"})}
    )
    decision = dedup.evaluate(asset)
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "conservative" in (decision.reason or "")


def test_dedup_reset_clears_registry():
    dedup = StructuralDeduplicator()
    dedup.evaluate(struct_asset("ast_c", CODE_A))
    assert dedup.registered == 1
    dedup.reset()
    assert dedup.registered == 0
    assert dedup.evaluate(struct_asset("ast_c", CODE_A)).action is DedupAction.ACTION_CREATE_NEW

# -- endpoint kind (http_wrapper / mcp_tool) ------------------------------------

CONFIG_A = {
    "url": "https://api.example.com/v1/users/123",
    "method": "GET",
    "parameters": {"id": "string"},
}
CONFIG_SAME = {
    "url": "https://api.example.com/v1/users/456",
    "method": "GET",
    "parameters": {"id": "string"},
}
CONFIG_METHOD = {
    "url": "https://api.example.com/v1/users/123",
    "method": "POST",
    "parameters": {"id": "string"},
}
CONFIG_MCP = {
    "name": "get_users",
    "inputSchema": {"properties": {"id": {"type": "string"}}},
}


def endpoint_asset(tool_id: str, config: dict) -> ToolAsset:
    """Build a draft http_wrapper asset carrying an endpoint signature."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace="team_demo/proj_demo",
        name="fetcher",
        version="0.1.0",
        summary="An HTTP endpoint helper.",
        code=json.dumps(config),
    )
    sig = endpoint_signature_of(json.dumps(config))
    return asset.model_copy(
        update={
            "classification": ToolClassification(
                domain="general",
                protocol=Protocol.HTTP_WRAPPER,
                tags=["http_wrapper"],
            ),
            "artifact": asset.artifact.model_copy(update={"cfg_signature": sig}),
        }
    )


def test_endpoint_signature_normalizes_path_ids():
    assert endpoint_signature_of(json.dumps(CONFIG_A)) == endpoint_signature_of(
        json.dumps(CONFIG_SAME)
    )


def test_endpoint_signature_mcp_tool():
    sig = decode_endpoint_signature(endpoint_signature_of(json.dumps(CONFIG_MCP)))
    assert sig["method"] == "invoke"
    assert sig["path"] == "/get_users"
    assert sig["params"] == ["id"]


def test_endpoint_method_change_scores_below_threshold():
    a = decode_endpoint_signature(endpoint_signature_of(json.dumps(CONFIG_A)))
    b = decode_endpoint_signature(endpoint_signature_of(json.dumps(CONFIG_METHOD)))
    assert endpoint_score(a, b).score < 0.88


def test_endpoint_dedup_merges_same_endpoint():
    dedup = StructuralDeduplicator()
    assert (
        dedup.evaluate(endpoint_asset("ast_ea", CONFIG_A)).action
        is DedupAction.ACTION_CREATE_NEW
    )
    decision = dedup.evaluate(endpoint_asset("ast_eb", CONFIG_SAME))
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE
    assert decision.level == 2
    assert decision.matched_tool_id == "ast_ea"


def test_endpoint_dedup_rejects_method_change():
    dedup = StructuralDeduplicator()
    dedup.evaluate(endpoint_asset("ast_ea", CONFIG_A))
    decision = dedup.evaluate(endpoint_asset("ast_em", CONFIG_METHOD))
    assert decision.action is DedupAction.ACTION_CREATE_NEW


def test_cross_kind_never_merges():
    dedup = StructuralDeduplicator(StructuralConfig(lsh_floor=0))
    dedup.evaluate(struct_asset("ast_ca", CODE_A))
    assert (
        dedup.evaluate(endpoint_asset("ast_ex", CONFIG_A)).action
        is DedupAction.ACTION_CREATE_NEW
    )
    reverse = StructuralDeduplicator(StructuralConfig(lsh_floor=0))
    reverse.evaluate(endpoint_asset("ast_ey", CONFIG_A))
    assert (
        reverse.evaluate(struct_asset("ast_cy", CODE_A)).action
        is DedupAction.ACTION_CREATE_NEW
    )


# -- LSH prefilter path ---------------------------------------------------------


def test_lsh_banding_finds_true_pair():
    # lsh_floor=0 forces the banding path even for a tiny registry.
    dedup = StructuralDeduplicator(StructuralConfig(lsh_floor=0))
    dedup.evaluate(struct_asset("ast_c", CODE_A))
    decision = dedup.evaluate(struct_asset("ast_rn", CODE_RENAME))
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE


def test_lsh_band_keys_are_deterministic_and_banded():
    groups = features(canonicalize(CODE_A))
    keys = lsh_band_keys(groups, 8)
    assert len(keys) == 8
    assert keys == lsh_band_keys(features(canonicalize(CODE_A)), 8)


# -- router wiring --------------------------------------------------------------


def test_router_l1_short_circuits_before_structural():
    router = FunnelRouter()
    first = router.evaluate(struct_asset("ast_r", CODE_A))
    assert first.action is DedupAction.ACTION_CREATE_NEW
    assert first.level == 2  # passed through Level 2, registered there
    second = router.evaluate(struct_asset("ast_r", CODE_A))
    assert second.action is DedupAction.ACTION_REUSE_INC
    assert second.level == 1  # Level 1 caught it; Level 2 never ran


def test_router_l2_merge_and_fresh_explanation():
    router = FunnelRouter()
    router.evaluate(struct_asset("ast_c", CODE_A))
    dup = router.evaluate(struct_asset("ast_rn", CODE_RENAME))
    assert dup.action is DedupAction.ACTION_CANDIDATE_MERGE
    assert dup.level == 2
    assert dup.matched_tool_id == "ast_c"
    fresh = router.evaluate(struct_asset("ast_d", CODE_DISTRACTOR))
    assert fresh.action is DedupAction.ACTION_CREATE_NEW
    assert "structural" in (fresh.reason or "")


def test_router_reset_clears_both_levels():
    router = FunnelRouter()
    router.evaluate(struct_asset("ast_r", CODE_A))
    router.reset()
    assert router.exact.registered == 0
    assert router.structural.registered == 0


# -- config validation ----------------------------------------------------------


def test_config_rejects_invalid_values():
    with pytest.raises(ValueError):
        StructuralConfig(weights={"n": 1.0})  # missing groups
    with pytest.raises(ValueError):
        StructuralConfig(weights={**DEFAULT_WEIGHTS, "n": 0.9})  # sum != 1
    with pytest.raises(ValueError):
        StructuralConfig(threshold=0.0)
    with pytest.raises(ValueError):
        StructuralConfig(penalty=-1.0)
    with pytest.raises(ValueError):
        StructuralConfig(lsh_bands=0)


# -- benchmark gate (T3.4 target) ----------------------------------------------


def test_benchmark_dedup_gate_meets_targets():
    from benchmarks.evaluate import evaluate_dedup, load_dataset

    result = evaluate_dedup(load_dataset())
    assert result["expected_nondup"] == 36
    assert result["recall"] >= 0.90
    assert result["fp_rate"] <= 0.05


# -- T3.4 funnel governance: semantic stub + naming conflicts --------------------


class _MergeSemantic:
    """Reserved-slot stand-in: reports a Level-3 merge candidate."""

    def evaluate(self, asset):
        return DeduplicationDecision(
            action=DedupAction.ACTION_CANDIDATE_MERGE,
            level=3,
            matched_tool_id="ast_sem",
            reason="semantic judge stand-in",
        )

    def reset(self):
        pass


class _RaisingExact:
    """Level-1 stand-in that always raises (error-containment probe)."""

    def evaluate(self, asset):
        raise RuntimeError("backend down")

    def reset(self):
        pass


def test_router_semantic_slot_merges_when_wired():
    router = FunnelRouter(semantic=_MergeSemantic())
    router.evaluate(struct_asset("ast_c", CODE_A))
    decision = router.evaluate(struct_asset("ast_d", CODE_DISTRACTOR))
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE
    assert decision.level == 3


def test_router_without_semantic_never_merges_past_l2():
    router = FunnelRouter()
    router.evaluate(struct_asset("ast_c", CODE_A))
    decision = router.evaluate(struct_asset("ast_d", CODE_DISTRACTOR))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert router.semantic is None


def test_level_error_routes_conservatively_create_new():
    router = FunnelRouter(exact=_RaisingExact())
    decision = router.evaluate(struct_asset("ast_c", CODE_A))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert decision.level == 1
    assert "Level-1 error" in (decision.reason or "")


def test_governed_name_suffixes_same_name_conflict():
    router = FunnelRouter()
    ns = "team_demo/proj_demo"

    def ingest(tool_id: str, code: str) -> str:
        """Govern then ingest one candidate; returns its governed name."""
        name = router.governed_name(ns, "helper")
        asset = struct_asset(tool_id, code).model_copy(update={"name": name})
        assert router.evaluate(asset).action is DedupAction.ACTION_CREATE_NEW
        return name

    assert ingest("ast_n1", CODE_A) == "helper"
    assert ingest("ast_n2", CODE_DISTRACTOR) == "helper_v2"
    assert ingest("ast_n3", CODE_TWEAK) == "helper_v3"


def test_governed_name_ignores_exact_reuse():
    router = FunnelRouter()
    ns = "team_demo/proj_demo"
    router.evaluate(struct_asset("ast_r1", CODE_A))
    router.evaluate(struct_asset("ast_r1", CODE_A))  # Level-1 REUSE_INC, no record
    assert router.governed_name(ns, "helper") == "helper_v2"
