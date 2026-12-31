"""T3.1 exact-hash dedup: funnel Level 1 (ARCHITECTURE_CONTRACTS.md §二.3).

Fingerprint layout follows the contract's Level-1 rule: match on
``ast_sha256`` **plus** ``input_schema_hash``; ``dependencies`` are compared
as a separate fingerprint so a dependency-only change routes to
``ACTION_UPGRADE_MINOR`` instead of a false ``ACTION_CREATE_NEW``.

Levels 2 (CFG/LSH structural) and 3 (semantic LLM judge) land in later
sessions; until then this level never merges non-identical contracts, so
renamed or semantically-equivalent captures stay conservatively
``ACTION_CREATE_NEW`` (GOAL.md attributes Recall ≥ 90% to the Phase 2
structural tier, not to this level).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from core.errors import PrecipitationError
from core.interfaces import IDeduplicator
from core.models import DedupAction, DeduplicationDecision, ToolAsset


def _sha256_hex(payload: str) -> str:
    """SHA-256 hex digest of one canonical string payload."""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def canonical_json(payload: Any) -> str:
    """Key-sorted, non-ASCII-preserving JSON serialization for fingerprints."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class AssetFingerprint:
    """Contract fingerprint of one asset, split per the Level-1 rule.

    Attributes:
        ast_sha256: normalized-AST fingerprint carried by the asset.
        input_schema_hash: SHA-256 of the canonical input-schema JSON.
        deps_hash: SHA-256 of the sorted dependency list.
    """

    ast_sha256: str
    input_schema_hash: str
    deps_hash: str

    @classmethod
    def of(cls, asset: ToolAsset) -> "AssetFingerprint":
        """Compute the three-way fingerprint of ``asset``.

        :param asset: normalized (or draft) asset.
        :returns: the immutable fingerprint triple.
        """
        return cls(
            ast_sha256=asset.artifact.ast_sha256,
            input_schema_hash=_sha256_hex(canonical_json(asset.contract.input_schema)),
            deps_hash=_sha256_hex(
                canonical_json(sorted(asset.runtime.dependencies))
            ),
        )


@dataclass
class _SeenEntry:
    """One registered fingerprint: where it matched and how often."""

    tool_id: str
    version: str
    deps_hash: str
    hit_count: int = 0


class ExactDeduplicator(IDeduplicator):
    """In-memory exact-hash funnel level (T3.1).

    State is per-funnel and resettable (``reset()``), which is what the
    benchmark harness uses to replay each tool family independently.
    When a backing :class:`~core.interfaces.IAssetStore` is supplied, every
    ``ACTION_REUSE_INC`` also atomically bumps the stored ``hit_count``.

    Fail-safe contract: any comparison error conservatively routes
    ``ACTION_CREATE_NEW`` — a dedup crash must never silently merge tools.
    """

    def __init__(self, store: Any | None = None, seed_from_store: bool = False) -> None:
        """Optionally bind a registry store for atomic hit_count updates.

        :param store: an ``IAssetStore`` implementation or ``None`` to keep
            hit counts internal to this funnel.
        :param seed_from_store: preload existing registry assets into the
            exact index. Off by default so store-bound funnels built for
            incremental hit accounting start empty; long-lived callers such
            as the DSH bridge enable it to recognize already-registered
            assets on a fresh process.
        """
        self._store = store
        self._seen: dict[tuple[str, str], _SeenEntry] = {}
        self._internal_hits: dict[str, int] = {}
        if seed_from_store:
            self._seed_from_store()

    def _seed_from_store(self) -> None:
        """Load existing registry assets into the in-memory exact index.

        Without seeding, a freshly constructed funnel bound to a populated
        store would report every re-ingest as ``ACTION_CREATE_NEW``. Errors
        are swallowed: dedup failure must stay conservative, never crash.
        """
        if self._store is None:
            return
        try:
            assets = self._store.list_assets()
        except Exception:
            return
        for asset in assets:
            try:
                fp = AssetFingerprint.of(asset)
            except Exception:
                continue
            key = (fp.ast_sha256, fp.input_schema_hash)
            self._seen.setdefault(
                key,
                _SeenEntry(
                    tool_id=asset.tool_id,
                    version=asset.version,
                    deps_hash=fp.deps_hash,
                ),
            )

    # -- IDeduplicator --------------------------------------------------------

    def evaluate(self, asset: ToolAsset) -> DeduplicationDecision:
        """Route one candidate through Level 1 (exact hash).

        :param asset: candidate normalized asset.
        :returns: ``ACTION_REUSE_INC`` on identical fingerprint + deps,
            ``ACTION_UPGRADE_MINOR`` when only dependencies changed, else
            ``ACTION_CREATE_NEW`` (also on any internal comparison error).
        """
        try:
            fp = AssetFingerprint.of(asset)
            key = (fp.ast_sha256, fp.input_schema_hash)
            hit = self._seen.get(key)
            if hit is not None:
                if hit.deps_hash == fp.deps_hash:
                    hit.hit_count += 1
                    self._internal_hits[hit.tool_id] = (
                        self._internal_hits.get(hit.tool_id, 0) + 1
                    )
                    self._bump_store_hit(hit.tool_id)
                    return DeduplicationDecision(
                        action=DedupAction.ACTION_REUSE_INC,
                        level=1,
                        matched_tool_id=hit.tool_id,
                        matched_version=hit.version,
                        score=1.0,
                        reason="exact ast_sha256 + input_schema match, deps unchanged",
                    )
                return DeduplicationDecision(
                    action=DedupAction.ACTION_UPGRADE_MINOR,
                    level=1,
                    matched_tool_id=hit.tool_id,
                    matched_version=hit.version,
                    score=1.0,
                    reason="ast+schema match but dependency set changed",
                )
            self._seen[key] = _SeenEntry(
                tool_id=asset.tool_id,
                version=asset.version,
                deps_hash=fp.deps_hash,
            )
            return DeduplicationDecision(
                action=DedupAction.ACTION_CREATE_NEW,
                level=1,
                reason="no exact match",
            )
        except PrecipitationError:
            raise
        except Exception as exc:  # fail-safe: never merge on uncertainty
            return DeduplicationDecision(
                action=DedupAction.ACTION_CREATE_NEW,
                level=1,
                reason=f"dedup comparison failed ({type(exc).__name__}); conservative route",
            )

    # -- observability / lifecycle ---------------------------------------------

    def reset(self) -> None:
        """Clear all fingerprints and hit counters (per-family replay)."""
        self._seen.clear()
        self._internal_hits.clear()

    @property
    def hit_counts(self) -> dict[str, int]:
        """REUSE_INC counters per matched tool_id (internal accounting)."""
        return dict(self._internal_hits)

    @property
    def registered(self) -> int:
        """Number of distinct fingerprints currently registered."""
        return len(self._seen)

    def _bump_store_hit(self, tool_id: str) -> None:
        """Atomically bump the stored hit_count; store errors stay internal."""
        if self._store is None:
            return
        try:
            self._store.increment_metric(tool_id, "hit_count", 1)
        except Exception:
            # Hit accounting is advisory; the decision itself is already made.
            pass
