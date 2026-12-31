"""Dedup funnel: exact hash + CFG structural + semantic judge live.

Implemented: ``exact.py`` (T3.1 SHA-256 family), ``structural.py``
(T3.2 CFG feature groups + LSH + veto), ``semantic.py`` (T3.3 cosine gate
+ bounded LLM judge), ``router.py`` (funnel short-circuit).
"""

from dedup.exact import AssetFingerprint, ExactDeduplicator, canonical_json
from dedup.router import FunnelRouter
from dedup.semantic import (
    BoundedLlmJudge,
    DailyTokenBudget,
    SemanticDedupConfig,
    SemanticDeduplicator,
)
from dedup.structural import (
    GROUPS,
    DEFAULT_WEIGHTS,
    ENDPOINT_WEIGHTS,
    StructuralConfig,
    StructuralDeduplicator,
    cfg_signature_of,
    decode_cfg_signature,
    decode_endpoint_signature,
    endpoint_band_keys,
    endpoint_score,
    endpoint_signature_of,
    features,
    canonicalize,
    lsh_band_keys,
    overlap,
    structural_score,
)

__all__ = [
    "AssetFingerprint",
    "ExactDeduplicator",
    "FunnelRouter",
    "canonical_json",
    "GROUPS",
    "DEFAULT_WEIGHTS",
    "ENDPOINT_WEIGHTS",
    "StructuralConfig",
    "StructuralDeduplicator",
    "cfg_signature_of",
    "decode_cfg_signature",
    "decode_endpoint_signature",
    "endpoint_band_keys",
    "endpoint_score",
    "endpoint_signature_of",
    "features",
    "canonicalize",
    "lsh_band_keys",
    "overlap",
    "structural_score",
]
