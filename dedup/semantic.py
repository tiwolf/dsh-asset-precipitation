"""T3.3 semantic dedup with LLM equivalence judge — funnel Level 3.

ARCHITECTURE_CONTRACTS.md §二.3 Level-3 rule: when the candidate's summary
embedding is within ``cosine_threshold`` (default **> 0.92**) of a registered
asset, an LLM judge performs the equivalence second opinion. The judge runs
under a hard **3 s** timeout and a **daily token budget**; timeout, budget
exhaustion, or unavailability MUST degrade to ``ACTION_CREATE_NEW`` (the
candidate still registers as an independent version) and never block the
pipeline — the funnel never merges on uncertainty.

The judge is the :class:`~core.interfaces.ILlmJudge` protocol: return ``True``
when contracts are equivalent and compatible, or a :class:`JudgeVerdict` for
a richer outcome (a verdict whose ``contract_compatible`` is False declines
the merge). :class:`BoundedLlmJudge` normalizes both into a
``(merge_allowed, reason)`` pair.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from datetime import date

from core.errors import PrecipitationError
from core.interfaces import IDeduplicator, ILlmJudge, utcnow
from core.models import (
    DedupAction,
    DeduplicationDecision,
    JudgeVerdict,
    ToolAsset,
)

#: Fallback text weight for token estimation (≈4 chars per token).
DEFAULT_CHARS_PER_TOKEN = 4


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity; zero-norm vectors score 0.0."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@dataclass(frozen=True)
class SemanticDedupConfig:
    """Deployment-tunable Level-3 knobs (contract: 0.92 cosine / 3 s / daily budget).

    :param cosine_threshold: candidate must score strictly above this against
        the best registered asset to trigger the judge.
    :param judge_timeout_sec: hard per-judgment wall-clock budget.
    :param daily_token_budget: UTC-day token allowance for judge prompts;
        exhaustion degrades every further judgment to CREATE_NEW until the
        day rolls over.
    :param chars_per_token: prompt-size estimator divisor.
    """

    cosine_threshold: float = 0.92
    judge_timeout_sec: float = 3.0
    daily_token_budget: int = 200_000
    chars_per_token: int = DEFAULT_CHARS_PER_TOKEN

    def __post_init__(self) -> None:
        if not 0.0 < self.cosine_threshold <= 1.0:
            raise ValueError(
                f"cosine_threshold must be in (0, 1], got {self.cosine_threshold}"
            )
        if self.judge_timeout_sec <= 0:
            raise ValueError(
                f"judge_timeout_sec must be > 0, got {self.judge_timeout_sec}"
            )
        if self.daily_token_budget <= 0:
            raise ValueError(
                f"daily_token_budget must be > 0, got {self.daily_token_budget}"
            )
        if self.chars_per_token <= 0:
            raise ValueError(
                f"chars_per_token must be > 0, got {self.chars_per_token}"
            )


class DailyTokenBudget:
    """All-or-nothing token counter with UTC-day rollover.

    A judgment either fits entirely in the remaining budget (and consumes)
    or is refused without partial consumption — refusing keeps the budget
    honest for larger prompts later the same day.
    """

    def __init__(self, daily_limit: int) -> None:
        """Create the budget.

        :param daily_limit: positive daily token allowance.
        :raises ValueError: when ``daily_limit`` is not positive.
        """
        if daily_limit <= 0:
            raise ValueError(f"daily_limit must be > 0, got {daily_limit}")
        self._limit = daily_limit
        self._day: date = utcnow().date()
        self._spent = 0

    @property
    def spent(self) -> int:
        """Tokens consumed on the current UTC day (rollover applied)."""
        self._rollover()
        return self._spent

    @property
    def remaining(self) -> int:
        """Tokens left on the current UTC day."""
        self._rollover()
        return self._limit - self._spent

    def try_consume(self, tokens: int) -> bool:
        """Consume ``tokens`` when the day's budget allows it.

        :param tokens: non-negative estimated prompt size.
        :returns: ``True`` when consumed, ``False`` when the budget is
            exhausted (nothing is consumed on refusal).
        """
        self._rollover()
        if tokens < 0 or tokens > self._limit - self._spent:
            return False
        self._spent += tokens
        return True

    def _rollover(self) -> None:
        today = utcnow().date()
        if today != self._day:
            self._day = today
            self._spent = 0


class BoundedLlmJudge:
    """Hard-budget wrapper around an :class:`ILlmJudge`.

    Every judgment runs on a daemon thread with a wall-clock join timeout;
    a stuck judge thread can never block the funnel (it is abandoned and
    daemonized so process exit stays clean). Token cost is estimated from
    the two contracts' canonical JSON and charged **before** the call —
    an attempted judgment spends budget regardless of outcome.

    Contract normalization: ``True`` or a ``JudgeVerdict`` with
    ``equivalent and contract_compatible`` allows the merge; ``False``, a
    declining verdict, timeout, budget exhaustion, or any judge exception
    all degrade to "do not merge".
    """

    def __init__(
        self,
        judge: ILlmJudge,
        config: SemanticDedupConfig | None = None,
        budget: DailyTokenBudget | None = None,
    ) -> None:
        """Wrap ``judge`` with the config's timeout and a daily budget.

        :param judge: the underlying equivalence judge.
        :param config: tunables; a default config is created when omitted.
        :param budget: shared budget counter; a fresh
            :class:`DailyTokenBudget` is created when omitted.
        """
        self._judge = judge
        self._config = config or SemanticDedupConfig()
        self._budget = budget or DailyTokenBudget(self._config.daily_token_budget)
        self.attempts = 0
        self.timeouts = 0
        self.declines = 0

    @property
    def budget(self) -> DailyTokenBudget:
        """The shared daily token budget (observability/tests)."""
        return self._budget

    def judge(self, candidate: ToolAsset, existing: ToolAsset) -> tuple[bool, str]:
        """Run one bounded equivalence judgment.

        :param candidate: incoming candidate asset.
        :param existing: best registered asset above the cosine threshold.
        :returns: ``(merge_allowed, reason)`` — ``merge_allowed`` is True
            only for an affirmative equivalent + contract-compatible verdict.
        """
        self.attempts += 1
        tokens = self._estimate_tokens(candidate, existing)
        if not self._budget.try_consume(tokens):
            return False, "daily token budget exhausted"
        box: dict[str, object] = {}

        def run() -> None:
            try:
                box["result"] = self._judge.judge_equivalence(candidate, existing)
            except Exception as exc:  # unavailable judge: degrade, never raise
                box["error"] = exc

        worker = threading.Thread(target=run, daemon=True, name="llm-judge")
        worker.start()
        worker.join(timeout=self._config.judge_timeout_sec)
        if worker.is_alive():
            self.timeouts += 1
            return False, f"judge timed out after {self._config.judge_timeout_sec}s"
        if "error" in box:
            exc = box["error"]
            assert isinstance(exc, Exception)
            return False, f"judge unavailable ({type(exc).__name__})"
        result = box.get("result")
        if isinstance(result, JudgeVerdict):
            if result.equivalent and result.contract_compatible:
                return True, result.reason or "judge: equivalent + contract compatible"
            self.declines += 1
            return False, result.reason or "judge: not equivalent / contract incompatible"
        if result is True:
            return True, "judge: equivalent"
        self.declines += 1
        return False, "judge: not equivalent"

    def _estimate_tokens(self, candidate: ToolAsset, existing: ToolAsset) -> int:
        """Estimate the judgment prompt size in tokens (canonical JSON length)."""
        payload = (
            candidate.contract.model_dump_json()
            + existing.contract.model_dump_json()
            + candidate.classification.model_dump_json()
            + existing.classification.model_dump_json()
        )
        return max(1, len(payload) // self._config.chars_per_token)


@dataclass
class _SemanticEntry:
    """One registered asset with its summary embedding."""

    asset: ToolAsset
    vector: list[float]


class SemanticDeduplicator(IDeduplicator):
    """Funnel Level 3: cosine gate + bounded LLM equivalence judge.

    The deduplicator keeps its own embedding registry (tool_id → asset +
    vector). A candidate scoring **strictly above** ``cosine_threshold``
    against the best registered asset triggers the judge; an affirmative
    judgment routes ``ACTION_CANDIDATE_MERGE`` (level 3), anything else —
    including every degradation path — registers the candidate and routes
    ``ACTION_CREATE_NEW``. The embedder must be fitted before first use
    (a ValueError from the embedder degrades conservatively like any other
    internal failure).
    """

    def __init__(
        self,
        judge: ILlmJudge,
        embedder: object,
        config: SemanticDedupConfig | None = None,
    ) -> None:
        """Wire the Level-3 deduplicator.

        :param judge: LLM equivalence judge (wrapped with hard budgets).
        :param embedder: object exposing ``embed(text) -> list[float]``
            (e.g. :class:`registry.hybrid_search.LocalTfIdfEmbedder`).
        :param config: tunables; defaults implement the contract numbers.
        """
        self._config = config or SemanticDedupConfig()
        self._embedder = embedder
        self._bounded = BoundedLlmJudge(judge, self._config)
        self._registered: dict[str, _SemanticEntry] = {}
        self.judge_calls = 0

    @property
    def config(self) -> SemanticDedupConfig:
        """The active tunables."""
        return self._config

    @property
    def budget(self) -> DailyTokenBudget:
        """The daily judge token budget (observability/tests)."""
        return self._bounded.budget

    @property
    def registered(self) -> int:
        """Number of assets currently in the semantic registry."""
        return len(self._registered)

    def register(self, asset: ToolAsset) -> None:
        """Add (or replace) one asset in the semantic registry.

        :param asset: asset whose summary embedding should be registered.
        """
        vector = self._embed(self._text_of(asset))
        self._registered[asset.tool_id] = _SemanticEntry(asset=asset, vector=vector)

    def evaluate(self, asset: ToolAsset) -> DeduplicationDecision:
        """Route one candidate through Level 3 (cosine gate + judge).

        :param asset: candidate normalized asset.
        :returns: ``ACTION_CANDIDATE_MERGE`` on an affirmative judgment
            against the best registered asset, else ``ACTION_CREATE_NEW``
            (also on below-threshold similarity and every degradation).
        """
        try:
            vector = self._embed(self._text_of(asset))
            best_id: str | None = None
            best_entry: _SemanticEntry | None = None
            best_sim = 0.0
            for tool_id, entry in self._registered.items():
                sim = _cosine(vector, entry.vector)
                if sim > best_sim:
                    best_id, best_entry, best_sim = tool_id, entry, sim
            if best_id is None or best_entry is None:
                self.register(asset)
                return DeduplicationDecision(
                    action=DedupAction.ACTION_CREATE_NEW,
                    level=3,
                    reason="empty semantic registry",
                )
            if best_sim <= self._config.cosine_threshold:
                self.register(asset)
                return DeduplicationDecision(
                    action=DedupAction.ACTION_CREATE_NEW,
                    level=3,
                    reason=(
                        f"best cosine {best_sim:.3f} <= threshold "
                        f"{self._config.cosine_threshold}"
                    ),
                )
            self.judge_calls += 1
            merge, reason = self._bounded.judge(asset, best_entry.asset)
            if merge:
                return DeduplicationDecision(
                    action=DedupAction.ACTION_CANDIDATE_MERGE,
                    level=3,
                    matched_tool_id=best_id,
                    matched_version=best_entry.asset.version,
                    score=best_sim,
                    reason=f"LLM judge approved merge: {reason}",
                )
            self.register(asset)
            return DeduplicationDecision(
                action=DedupAction.ACTION_CREATE_NEW,
                level=3,
                reason=f"judge declined merge: {reason}",
            )
        except PrecipitationError:
            raise
        except Exception as exc:  # fail-safe: never merge on uncertainty
            return DeduplicationDecision(
                action=DedupAction.ACTION_CREATE_NEW,
                level=3,
                reason=f"semantic comparison failed ({type(exc).__name__}); conservative route",
            )

    def reset(self) -> None:
        """Clear the registry and judge counters (per-family replay)."""
        self._registered.clear()
        self.judge_calls = 0
        self._bounded.attempts = 0
        self._bounded.timeouts = 0
        self._bounded.declines = 0

    def _embed(self, text: str) -> list[float]:
        """Embed ``text``, fitting one-shot embedders on first use."""
        embedder = self._embedder
        if getattr(embedder, "fitted", True) is False and hasattr(embedder, "fit"):
            embedder.fit([text])  # type: ignore[attr-defined]
        return embedder.embed(text)  # type: ignore[attr-defined]

    @staticmethod
    def _text_of(asset: ToolAsset) -> str:
        """Embedding text of one asset (same field mix as retrieval)."""
        return (
            f"{asset.name} {asset.contract.summary} "
            f"{' '.join(asset.classification.tags)}"
        )
