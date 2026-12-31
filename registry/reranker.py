"""Multi-dimensional reranking with cold-start exploration (Session 7, T4.4).

Composite score per the contract default weights: **relevance 50% + historical
execution success rate 30% + team popularity 20%**. The success rate is
Bayesian-smoothed so a tool with one lucky invocation cannot dominate the
ranking: ``smoothed = (success + m·p) / (invokes + m)`` shrinks small samples
toward the prior ``p`` with ``m`` pseudo-trials of weight.

Exploration slots break the rich-get-richer loop: within the Top-5 output, one
fixed slot is reserved for a tool registered within the last 7 days whose
``hit_count`` is still below 5. The slot is non-destructive — when the best
fresh candidate already earned a place by composite score it is only marked,
never duplicated or displaced.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from core.models import ToolMetrics


@dataclass
class RerankConfig:
    """Deployment-tunable reranking knobs (weights must sum to 1)."""

    relevance_weight: float = 0.5
    success_weight: float = 0.3
    popularity_weight: float = 0.2
    #: Pseudo-trials of Bayesian smoothing (prior weight against raw counts).
    bayes_prior_trials: int = 10
    #: Prior success rate the small samples shrink toward.
    bayes_prior_rate: float = 0.8
    #: Freshness window of the exploration slot.
    exploration_window_days: int = 7
    #: Hit-count ceiling of the exploration slot.
    exploration_hit_threshold: int = 5
    #: Number of reserved exploration slots in the output.
    exploration_slots: int = 1

    def __post_init__(self) -> None:
        """Fail loud on impossible configurations."""
        total = (
            self.relevance_weight
            + self.success_weight
            + self.popularity_weight
        )
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"rerank weights must sum to 1.0, got {total}")
        if min(
            self.relevance_weight, self.success_weight, self.popularity_weight
        ) < 0.0:
            raise ValueError("rerank weights must be >= 0")
        if self.bayes_prior_trials < 0:
            raise ValueError(f"bayes_prior_trials must be >= 0, got {self.bayes_prior_trials}")
        if not 0.0 <= self.bayes_prior_rate <= 1.0:
            raise ValueError(f"bayes_prior_rate must be in [0, 1], got {self.bayes_prior_rate}")
        if self.exploration_window_days < 0 or self.exploration_hit_threshold < 0:
            raise ValueError("exploration window/threshold must be >= 0")
        if self.exploration_slots < 0:
            raise ValueError(f"exploration_slots must be >= 0, got {self.exploration_slots}")


def bayesian_success_rate(
    success_count: int,
    invoke_count: int,
    prior_trials: int = 10,
    prior_rate: float = 0.8,
) -> float:
    """Smoothed success rate of one tool.

    :param success_count: successful invocations so far.
    :param invoke_count: total invocations so far.
    :param prior_trials: pseudo-trials ``m`` carrying the prior.
    :param prior_rate: prior success rate ``p``.
    :returns: ``(success + m·p) / (invoke + m)`` in [0, 1]; a 1/1 record with
        the defaults lands at 0.818, below a well-established 90/100 record
        (0.891) — one lucky success cannot dominate.
    """
    return (success_count + prior_trials * prior_rate) / (invoke_count + prior_trials)


def _as_utc(value: datetime) -> datetime:
    """Normalize a datetime to aware UTC (naive values are read as UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@dataclass(frozen=True)
class RerankItem:
    """One reranking candidate with its retrieval relevance and usage metrics."""

    tool_id: str
    #: Raw retrieval score (RRF or BM25 — any scale; normalized internally).
    relevance: float
    metrics: ToolMetrics
    created_at: datetime


@dataclass(frozen=True)
class RerankedTool:
    """One ranked output entry of :meth:`Reranker.rerank`."""

    tool_id: str
    #: Composite score (weights applied, in [0, 1]).
    score: float
    #: True when this entry occupies a reserved exploration slot.
    is_exploration_slot: bool
    #: 1-based position in the output.
    rank: int


class Reranker:
    """Composite reranker with Bayesian-smoothed success and exploration slots."""

    def __init__(self, config: RerankConfig | None = None) -> None:
        """Wire the reranker.

        :param config: weight/smoothing/exploration tunables; defaults apply.
        """
        self._config = config or RerankConfig()

    def rerank(
        self,
        items: list[RerankItem],
        now: datetime,
        top_k: int = 5,
    ) -> list[RerankedTool]:
        """Rank candidates by composite score and reserve exploration slots.

        :param items: candidates (relevance may be on any positive scale).
        :param now: reference instant for the freshness window (aware or naive).
        :param top_k: output size (exploration slots live inside it).
        :returns: at most ``top_k`` :class:`RerankedTool` entries in rank order;
            empty input yields an empty list.
        """
        config = self._config
        if not items or top_k <= 0:
            return []
        now = _as_utc(now)
        max_relevance = max(item.relevance for item in items)
        max_hits = max(item.metrics.hit_count for item in items)
        scored: list[tuple[RerankItem, float]] = []
        for item in items:
            relevance = (
                item.relevance / max_relevance if max_relevance > 0.0 else 0.0
            )
            success = bayesian_success_rate(
                item.metrics.success_count,
                item.metrics.invoke_count,
                config.bayes_prior_trials,
                config.bayes_prior_rate,
            )
            popularity = (
                item.metrics.hit_count / max_hits if max_hits > 0 else 0.0
            )
            composite = (
                config.relevance_weight * relevance
                + config.success_weight * success
                + config.popularity_weight * popularity
            )
            scored.append((item, composite))
        scored.sort(key=lambda pair: (-pair[1], pair[0].tool_id))

        selected = scored[:top_k]
        marks: set[str] = set()
        window = timedelta(days=config.exploration_window_days)
        fresh = [
            (item, composite)
            for item, composite in scored
            if (now - _as_utc(item.created_at)) <= window
            and item.metrics.hit_count < config.exploration_hit_threshold
        ]
        if fresh and config.exploration_slots > 0:
            best_fresh = max(fresh, key=lambda pair: pair[1])
            chosen = {item.tool_id for item, _ in selected}
            if best_fresh[0].tool_id in chosen:
                marks.add(best_fresh[0].tool_id)
            elif len(selected) >= top_k:
                # Reserve the last slot for the fresh candidate (non-destructive
                # when fewer than top_k results exist: just append).
                selected = selected[: top_k - 1] + [best_fresh]
                marks.add(best_fresh[0].tool_id)
            else:
                selected = selected + [best_fresh]
                marks.add(best_fresh[0].tool_id)

        return [
            RerankedTool(
                tool_id=item.tool_id,
                score=round(composite, 6),
                is_exploration_slot=item.tool_id in marks,
                rank=rank + 1,
            )
            for rank, (item, composite) in enumerate(selected)
        ]