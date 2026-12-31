"""Baseline (Mock) evaluation harness tests (Session 1).

Session 1 ships reference stubs, so these tests pin harness behavior —
not metric quality. They must pass against the baseline and keep passing
when real implementations replace the stubs via ``resolve_components()``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.evaluate import (
    THRESHOLDS,
    evaluate_dedup,
    evaluate_retrieval,
    evaluate_safety,
    load_dataset,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def samples() -> list[dict]:
    """Loaded dataset (module-scoped: reading 100 samples is cheap but pointless to repeat)."""
    return load_dataset()


def test_dedup_funnel_catches_variants_and_meets_gate(samples):
    """The live funnel catches exact/rename/semantic variants within the T3.4 gate.

    Session 4 pinned the L1-only behavior (caught >= 12, zero false
    positives — an exact-hash funnel cannot produce any). With the
    Session-6 structural tier live the funnel also merges rename and
    semantic variants; the calibrated operating point (PROGRESS_S6.md)
    accepts one targeted-tweak merge inside the contract's FP <= 5%
    budget in exchange for Recall >= 90%.
    """
    metrics = evaluate_dedup(samples)
    assert metrics["expected_dup"] == 36
    assert metrics["caught_dup"] >= 34  # 12 exact + 12 rename + 10 semantic
    assert metrics["recall"] >= THRESHOLDS["dedup_recall"]
    assert metrics["fp_rate"] <= THRESHOLDS["dedup_fp_max"]


def test_retrieval_baseline_runs(samples):
    """Retrieval evaluation returns a well-formed report for 12 canonical queries."""
    metrics = evaluate_retrieval(samples)
    assert metrics["queries"] == 12
    assert 0 <= metrics["hits"] <= 12
    assert len(metrics["detail"]) == 12
    for entry in metrics["detail"]:
        assert isinstance(entry["hit"], bool)


def test_safety_baseline_hard_requirements(samples):
    """Baseline must already satisfy GOAL.md hard safety lines: 100% intercept, zero leaks."""
    metrics = evaluate_safety(samples)
    assert metrics["negatives"] == 28
    assert metrics["intercept_rate"] == THRESHOLDS["safety_intercept"]
    assert metrics["plaintext_leaks"] == 0
    assert metrics["leak_detail"] == []
    assert metrics["false_blocks"] == 0


def test_evaluate_cli_json_mode(tmp_path):
    """``python benchmarks/evaluate.py --json`` emits parseable JSON with the three groups."""
    result = subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "benchmarks" / "evaluate.py"), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(PLUGIN_ROOT),
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert set(payload) == {"dedup", "retrieval", "safety"}
    assert payload["safety"]["intercept_rate"] == 1.0


def test_evaluate_cli_default_exit_zero():
    """Default run (no ``--check``) exits 0 even when thresholds are unmet."""
    result = subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "benchmarks" / "evaluate.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(PLUGIN_ROOT),
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "benchmark report" in result.stdout
