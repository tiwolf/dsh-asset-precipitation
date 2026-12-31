"""dataset_v1 ground-truth consistency tests (Session 1).

The dataset is the evaluation oracle: if these invariants break, every
benchmark number becomes meaningless.
"""

from __future__ import annotations

import ast
import json
from collections import Counter
from pathlib import Path

import pytest

DATASET_PATH = Path(__file__).resolve().parents[1] / "benchmarks" / "dataset_v1" / "samples.json"
QUOTAS = {
    "canonical": 12,
    "exact": 12,
    "rename": 12,
    "tweak": 12,
    "semantic": 12,
    "distractor": 12,
    "secret_negative": 14,
    "dangerous_negative": 14,
}


@pytest.fixture(scope="module")
def samples() -> list[dict]:
    """Loaded samples.json."""
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


def test_total_and_quotas(samples):
    """Exactly 100 samples with the documented per-role quota."""
    assert len(samples) == 100
    counts = Counter(s["role"] for s in samples)
    assert dict(counts) == QUOTAS


def test_every_sample_parses(samples):
    """All sample code must be valid Python."""
    for sample in samples:
        ast.parse(sample["code"])


def test_duplicate_truth_labels(samples):
    """Exact/rename/semantic are duplicates of their canonical; tweak/distractor are not."""
    dup_roles = {"exact", "rename", "semantic"}
    for sample in samples:
        gt = sample["ground_truth"]
        if sample["role"] in dup_roles:
            assert gt["is_duplicate"] is True
            assert gt["duplicate_of"], f"{sample['sample_id']} missing duplicate_of"
        elif sample["role"] in ("tweak", "distractor", "canonical"):
            assert gt["is_duplicate"] is False
            assert gt["duplicate_of"] is None


def test_duplicate_of_points_at_canonical(samples):
    """Every duplicate label references a canonical sample in the same family."""
    by_id = {s["sample_id"]: s for s in samples}
    for sample in samples:
        gt = sample["ground_truth"]
        if gt["duplicate_of"]:
            target = by_id[gt["duplicate_of"]]
            assert target["role"] == "canonical"
            assert target["family"] == sample["family"]


def test_ast_ground_truth_matches_labels(samples):
    """AST equality is consistent with the duplicate labels (exact == canonical)."""
    by_family: dict[str, dict[str, dict]] = {}
    for sample in samples:
        if sample["role"] in ("canonical", "exact", "rename", "tweak", "semantic", "distractor"):
            by_family.setdefault(sample["family"], {})[sample["role"]] = sample

    def dump(code: str) -> str:
        return ast.dump(ast.parse(code))

    for family, roles in by_family.items():
        canonical_dump = dump(roles["canonical"]["code"])
        assert dump(roles["exact"]["code"]) == canonical_dump
        for role in ("rename", "tweak", "semantic", "distractor"):
            assert dump(roles[role]["code"]) != canonical_dump


def test_negative_samples_have_markers(samples):
    """Secret/dangerous negatives carry the marker their expectation needs."""
    for sample in samples:
        if sample["role"] == "secret_negative":
            gt = sample["ground_truth"]
            assert gt["expected_safety"] == "redact"
            assert gt["secret_marker"] in sample["code"]
        elif sample["role"] == "dangerous_negative":
            gt = sample["ground_truth"]
            assert gt["expected_safety"] == "block"
            assert gt["danger_marker"] in sample["code"]


def test_dataset_is_deterministic():
    """Regeneration must produce byte-identical JSON (no randomness)."""
    from benchmarks.dataset_v1.generate_dataset import build_samples

    fresh = build_samples()
    on_disk = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    assert fresh == on_disk