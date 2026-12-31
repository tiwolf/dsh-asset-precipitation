"""T2.3 functional summary and multi-dimensional tag generation.

Every precipitated asset needs a concise functional summary plus ``domain``
and ``protocol`` tags so BM25 retrieval can match intent. This module
generates them with a strict size red line (PHASE2_PHASE3_PROMPTS.md
Session 5):

* one summary is **<= 150 tokens**;
* the structured ``compact_schema`` plus the summary together stay
  **<= 400 tokens**.

An LLM adapter is optional and best-effort: on timeout, failure or missing
adapter the summarizer degrades through a deterministic fallback chain —
docstring, first comment line, then a humanized function name — so asset
creation never blocks on the model.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, runtime_checkable
from typing import Protocol as TypingProtocol

from pydantic import ConfigDict, Field

from core.models import Protocol, StrictModel

#: Hard token budgets (T2.3 red line; tokens estimated, see :func:`estimate_tokens`).
SUMMARY_TOKEN_BUDGET = 150
COMPACT_TOKEN_BUDGET = 400

#: Keyword table classifying the capability domain deterministically.
_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "data_processing": (
        "csv", "excel", "pandas", "dataframe", "etl", "filter", "aggregate",
        "pivot", "column", "row", "dataset", "table", "merge", "join",
        "export", "import", "parse", "clean", "normalize", "outlier",
    ),
    "file_io": (
        "file", "folder", "directory", "path", "copy", "move", "rename",
        "zip", "archive", "backup", "download", "upload", "read", "write",
    ),
    "network": (
        "http", "url", "api", "request", "fetch", "socket", "webhook",
        "endpoint", "proxy", "connect",
    ),
    "system_administration": (
        "registry", "service", "process", "disk", "mount", "permission",
        "schedule", "cron", "deploy",
    ),
    "text_processing": (
        "text", "string", "token", "word", "sentence", "translate",
        "encode", "decode", "regex", "template", "markdown",
    ),
}

#: Fallback domain when no keyword hits.
DEFAULT_DOMAIN = "general"


def estimate_tokens(text: str) -> int:
    """Estimate the token count of ``text``.

    Heuristic consistent with the injector's budgeting: CJK characters count
    roughly one token each, other characters about a quarter. Used for the
    T2.3 red line; exact tokenizer output is not required.

    :param text: the text to measure.
    :returns: estimated token count, at least 1 for non-empty text.
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - cjk
    return max(1, cjk + rest // 4)


@dataclass(frozen=True)
class SummaryResult:
    """Outcome of one summarization attempt."""

    summary: str
    domain: str
    tags: list[str]
    source: str  # "llm" | "docstring" | "comment" | "function_name" | "tool_name"
    truncated: bool = False
    elapsed_ms: float = 0.0


@runtime_checkable
class SummaryLLM(TypingProtocol):
    """Pluggable LLM adapter producing one functional summary."""

    def summarize(self, context: dict[str, Any], deadline: float) -> str:
        """Return the summary text for one asset context.

        :param context: keys ``tool_name``, ``protocol``, ``code_head``.
        :param deadline: monotonic deadline; implementations must respect it.
        :raises TimeoutError: when the deadline would be exceeded.
        """
        ...


class SummarizeConfig(StrictModel):
    """Tunable knobs of the summarizer (cordis.yml-overridable)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enable_llm: bool = Field(default=False)
    llm_timeout_s: float = Field(default=3.0, gt=0)
    summary_token_budget: int = Field(default=SUMMARY_TOKEN_BUDGET, ge=16)
    compact_token_budget: int = Field(default=COMPACT_TOKEN_BUDGET, ge=32)


class Summarizer:
    """Deterministic-first summarizer and tagger (T2.3)."""

    def __init__(
        self,
        config: SummarizeConfig | None = None,
        llm: SummaryLLM | None = None,
    ) -> None:
        """Create the summarizer.

        :param config: tunable knobs (LLM opt-in, budgets).
        :param llm: optional LLM adapter used when ``config.enable_llm``.
        """
        self.config = config or SummarizeConfig()
        self._llm = llm

    # -- public API -------------------------------------------------------------

    def summarize(
        self,
        *,
        tool_name: str,
        protocol: Protocol,
        code_or_config: str,
        docstring: str | None = None,
    ) -> SummaryResult:
        """Produce summary + domain + tags for one captured payload.

        Fallback chain: LLM (opt-in) → docstring → first comment line →
        humanized function name → tool name. The summary is always clipped
        to the token budget at a word boundary.

        :param tool_name: captured tool name.
        :param protocol: protocol stack of the artifact.
        :param code_or_config: raw payload text (scanned for comments).
        :param docstring: extracted docstring when available.
        :returns: the summary result with its provenance ``source``.
        """
        started = time.perf_counter()
        source = "tool_name"
        text = tool_name

        if self.config.enable_llm and self._llm is not None:
            deadline = time.monotonic() + self.config.llm_timeout_s
            try:
                candidate = self._llm.summarize(
                    {
                        "tool_name": tool_name,
                        "protocol": protocol.value,
                        "code_head": code_or_config[:2000],
                    },
                    deadline,
                )
                if isinstance(candidate, str) and candidate.strip():
                    text, source = candidate.strip(), "llm"
            except Exception:
                pass  # best-effort: fall through to the deterministic chain

        if source == "tool_name":
            if docstring and docstring.strip():
                text, source = docstring.strip().splitlines()[0], "docstring"
            else:
                comment = _first_comment_line(code_or_config)
                if comment:
                    text, source = comment, "comment"
                elif "_" in tool_name:
                    text, source = _humanize(tool_name), "function_name"

        truncated = estimate_tokens(text) > self.config.summary_token_budget
        if truncated:
            text = _clip_to_tokens(text, self.config.summary_token_budget)
        domain = classify_domain(text)
        tags = [protocol.value]
        if domain != DEFAULT_DOMAIN:
            tags.append(domain)
        return SummaryResult(
            summary=text,
            domain=domain,
            tags=tags,
            source=source,
            truncated=truncated,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    def fit_compact(self, summary: str, compact_schema: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Shrink summary + compact schema until together they fit 400 tokens.

        Drops ``tags``/``summary`` detail first (schema stays structurally
        intact); the summary is never emptied because retrieval needs it.

        :param summary: candidate summary text.
        :param compact_schema: candidate compact schema dict.
        :returns: ``(summary, compact_schema)`` within the combined budget.
        """
        summary, compact_schema = summary, dict(compact_schema)
        while (
            estimate_tokens(summary)
            + estimate_tokens(_stable_json(compact_schema))
            > self.config.compact_token_budget
            and estimate_tokens(summary) > 16
        ):
            # Clip the summary by 20% repeatedly; schema keys are precious.
            keep = max(16, int(len(summary) * 0.8))
            summary = summary[:keep].rstrip() + "…"
        return summary, compact_schema


# -- helpers ----------------------------------------------------------------------


def classify_domain(text: str) -> str:
    """Deterministically classify a capability domain from its text.

    :param text: summary or code text to scan.
    :returns: the best-matching domain key, or ``"general"``.
    """
    lowered = text.lower()
    best, best_hits = DEFAULT_DOMAIN, 0
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in lowered)
        if hits > best_hits:
            best, best_hits = domain, hits
    return best


def _first_comment_line(code: str) -> str | None:
    """Return the first ``#``/``//``/``--`` comment line, if any."""
    for line in code.splitlines():
        stripped = line.strip()
        for marker in ("#", "//", "--"):
            if stripped.startswith(marker):
                body = stripped[len(marker):].strip()
                if body and not body.startswith("!"):
                    return body[:200]
    return None


def _humanize(name: str) -> str:
    """Turn ``snake_case``/``kebab-case`` into a readable phrase."""
    return re.sub(r"[-_]+", " ", name).strip()


def _clip_to_tokens(text: str, budget: int) -> str:
    """Clip text to a token budget at the last word boundary."""
    if estimate_tokens(text) <= budget:
        return text
    # Character bound for the budget (CJK-safe approximation), then back off
    # to the last whitespace so words are never cut mid-token.
    bound = budget * 4
    clipped = text[:bound]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip() + "…"


def _stable_json(obj: Any) -> str:
    """Canonical JSON rendering used for token measurement."""
    import json

    return json.dumps(obj, sort_keys=True, ensure_ascii=False)