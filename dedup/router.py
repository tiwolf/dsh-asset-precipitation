"""Funnel short-circuit router (ARCHITECTURE_CONTRACTS.md §二.3).

Level order: exact hash (T3.1) → CFG structural (T3.2) → semantic LLM
judge (T3.3, Session 8). Each level short-circuits on a duplicate decision;
anything that reaches the end of the funnel without a match routes
``ACTION_CREATE_NEW``. Levels 1-2 are live; the semantic slot is a declared
reserved stub (T3.3) that never merges on its own until Session 8 lands.

Namespace naming-conflict governance (T3.4): every ``ACTION_CREATE_NEW``
outcome records the asset's ``(namespace, name)``; :meth:`governed_name`
hands the caller a namespace-unique name by appending a functional semantic
suffix (``_v2``, ``_v3`` ...) when a same-name tool with different logic
already exists in the namespace. Any level that raises routes conservatively
to ``ACTION_CREATE_NEW`` — the funnel never merges on uncertainty.
"""

from __future__ import annotations

import collections

from core.interfaces import IDeduplicator
from core.models import DedupAction, DeduplicationDecision, ToolAsset
from dedup.exact import ExactDeduplicator
from dedup.structural import StructuralDeduplicator


class FunnelRouter(IDeduplicator):
    """Three-level dedup funnel with short-circuit evaluation."""

    def __init__(
        self,
        exact: ExactDeduplicator | None = None,
        structural: StructuralDeduplicator | None = None,
        semantic: IDeduplicator | None = None,
    ) -> None:
        """Wire the funnel around the live Levels 1-2 and the reserved Level 3.

        :param exact: Level-1 implementation; a fresh
            :class:`ExactDeduplicator` is created when omitted.
        :param structural: Level-2 implementation; a fresh
            :class:`StructuralDeduplicator` is created when omitted.
        :param semantic: Level-3 (T3.3) implementation; ``None`` keeps the
            reserved stub — the funnel then never merges past Level 2.
        """
        self._exact = exact or ExactDeduplicator()
        self._structural = structural or StructuralDeduplicator()
        self._semantic = semantic
        self._names: collections.Counter[tuple[str, str]] = collections.Counter()

    @property
    def exact(self) -> ExactDeduplicator:
        """The live Level-1 deduplicator (tests and tooling inspect it)."""
        return self._exact

    @property
    def structural(self) -> StructuralDeduplicator:
        """The live Level-2 deduplicator (tests and tooling inspect it)."""
        return self._structural

    @property
    def semantic(self) -> IDeduplicator | None:
        """The reserved Level-3 slot (``None`` until Session 8 lands T3.3)."""
        return self._semantic

    def evaluate(self, asset: ToolAsset) -> DeduplicationDecision:
        """Run the funnel; first duplicate decision wins.

        :param asset: candidate normalized asset.
        :returns: the Level-1 decision on an exact match, else the Level-2
            decision, else the Level-3 decision when a semantic judge is
            wired. A final ``ACTION_CREATE_NEW`` (also when any level
            raises) records ``(namespace, name)`` for :meth:`governed_name`.
        """
        try:
            decision = self._exact.evaluate(asset)
        except Exception as exc:  # fail-safe: never merge on uncertainty
            return self._record_new(
                asset, 1, f"Level-1 error ({type(exc).__name__}); conservative route"
            )
        if decision.action is not DedupAction.ACTION_CREATE_NEW:
            return decision
        try:
            decision = self._structural.evaluate(asset)
        except Exception as exc:  # fail-safe: never merge on uncertainty
            return self._record_new(
                asset, 2, f"Level-2 error ({type(exc).__name__}); conservative route"
            )
        if decision.action is not DedupAction.ACTION_CREATE_NEW:
            return decision
        if self._semantic is not None:
            try:
                decision = self._semantic.evaluate(asset)
            except Exception as exc:  # fail-safe: never merge on uncertainty
                return self._record_new(
                    asset, 3, f"Level-3 error ({type(exc).__name__}); conservative route"
                )
            if decision.action is DedupAction.ACTION_CREATE_NEW:
                # T3.4: a Level-3 create-new is still a create-new outcome —
                # record it so governed_name suffixes same-name collisions.
                self._names[(asset.namespace, asset.name)] += 1
            return decision
        self._names[(asset.namespace, asset.name)] += 1
        return decision

    def governed_name(self, namespace: str, name: str) -> str:
        """Namespace-unique name for an ``ACTION_CREATE_NEW`` registration.

        T3.4 naming-conflict governance: when a same-name tool with
        different logic already exists in ``namespace`` (recorded by an
        earlier ``ACTION_CREATE_NEW`` outcome), append a functional semantic
        suffix (``_v2``, ``_v3`` ...) until the name is free. Callers resolve
        the name *before* ingesting the asset; merging into the version tree
        stays an asset-owner decision — the suffix keeps ingestion unblocked.

        :param namespace: the asset namespace.
        :param name: the candidate tool name.
        :returns: ``name`` when free, else ``name_v2``/``name_v3``/...
        """
        if not self._names.get((namespace, name)):
            return name
        i = 2
        while self._names.get((namespace, f"{name}_v{i}")):
            i += 1
        return f"{name}_v{i}"

    def _record_new(
        self, asset: ToolAsset, level: int, reason: str
    ) -> DeduplicationDecision:
        """Record a conservative create-new outcome and build its decision."""
        self._names[(asset.namespace, asset.name)] += 1
        return DeduplicationDecision(
            action=DedupAction.ACTION_CREATE_NEW, level=level, reason=reason
        )

    def reset(self) -> None:
        """Clear every live level's state and the name registry (replay)."""
        self._exact.reset()
        self._structural.reset()
        self._names.clear()