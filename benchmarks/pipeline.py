"""Component resolution: prefer real pipeline modules, fall back to mock stubs.

Each ``resolve_*`` function tries the real implementation module first (which
lands in Sessions 2–9) and falls back to the Session 1 baseline stub when the
module does not exist yet. This keeps ``evaluate.py`` runnable at every stage
and makes the mock→real transition a no-op for callers.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any

from core.interfaces import (
    IDeduplicator,
    IPreflightInjector,
    ISanitizationGate,
    IAssetStore,
)
from core.models import ToolAsset


def _try_import(module_name: str, attr_name: str) -> Any | None:
    """Import ``module_name.attr_name`` or return ``None`` when unavailable."""
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return None
    return getattr(module, attr_name, None)


@dataclass
class Components:
    """Resolved component set for one evaluation/ingestion run."""

    dedup: IDeduplicator
    sanitizer: ISanitizationGate
    store: IAssetStore

    def make_injector(self, candidates: list[ToolAsset]) -> IPreflightInjector:
        """Build a preflight injector over ``candidates`` (real module if present)."""
        real = _try_import("injector.preflight", "PreflightInjector")
        if real is not None:
            return real(candidates=candidates)  # type: ignore[call-arg]
        from benchmarks.baseline_stubs import BaselineInjector

        return BaselineInjector(candidates)


def resolve_components() -> Components:
    """Resolve dedup/sanitizer/store with stub fallbacks (Session 1 baseline)."""
    dedup_cls = _try_import("dedup.router", "FunnelRouter") or _try_import(
        "dedup.exact", "ExactDeduplicator"
    )
    if dedup_cls is None:
        from benchmarks.baseline_stubs import BaselineDeduplicator

        dedup_cls = BaselineDeduplicator

    sanitizer_cls = _try_import("sanitizer.gate", "SanitizationGate") or _try_import(
        "sanitizer.pipeline", "SanitizationGate"
    ) or _try_import("sanitizer.static_gate", "StaticGate")
    if sanitizer_cls is None:
        from benchmarks.baseline_stubs import BaselineSanitizer

        sanitizer_cls = BaselineSanitizer

    store_cls = _try_import("registry.asset_store", "SqliteAssetStore") or _try_import(
        "registry.asset_store", "DictAssetStore"
    )
    if store_cls is None:
        from benchmarks.baseline_stubs import DictStore

        store_cls = DictStore

    dedup = dedup_cls()
    # Wire the real Level-3 semantic tier (T3.3): bounded judge + local
    # TF-IDF embedder. The offline judge keeps the benchmark deterministic
    # when no LLM endpoint is configured; production bridge uses the
    # OpenAI-compatible judge when credentials are present.
    try:
        from dedup.llm_judge import SignatureEquivalenceJudge
        from dedup.semantic import SemanticDeduplicator
        from dedup.router import FunnelRouter
        from registry.hybrid_search import LocalTfIdfEmbedder
    except ImportError:
        pass
    else:
        if isinstance(dedup, FunnelRouter):
            dedup = FunnelRouter(
                exact=dedup.exact,
                structural=dedup.structural,
                semantic=SemanticDeduplicator(
                    judge=SignatureEquivalenceJudge(),
                    embedder=LocalTfIdfEmbedder(),
                ),
            )
    return Components(dedup=dedup, sanitizer=sanitizer_cls(), store=store_cls())
