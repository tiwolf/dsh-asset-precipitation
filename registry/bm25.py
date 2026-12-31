"""Lightweight BM25 inverted index — the Session 4 retrieval tier (T4.3a).

Field-weighted single-corpus BM25 (k1/b configurable): name tokens are
repeated ``name_weight`` times, tags ``tag_weight`` times, so identifier
overlap dominates while summary prose still contributes. CJK text is
tokenized into character bigrams because intents like
"帮我把订单表导出 CSV 里的异常金额过滤掉" have no whitespace word
boundaries; English queries use plain word tokens.

Status policy (T4.3 contract) is applied by the caller through
:func:`status_factor` multipliers: ``Quarantined`` assets are filtered out
entirely, ``Deprecated`` collapsed to a low factor, ``Draft`` demoted.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field

from core.models import ToolAsset, ToolStatus

#: Word tokens: ASCII letters/digits runs (already lowercased input).
_WORD_RE = re.compile(r"[a-z0-9]+")
#: CJK unified ideographs — each maximal run becomes character bigrams.
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


@dataclass(frozen=True)
class Bm25Config:
    """Tunable BM25 parameters (deployment-varying, not protocol constants)."""

    k1: float = 1.5
    b: float = 0.75
    name_weight: float = 3.0
    tag_weight: float = 2.0
    summary_weight: float = 1.0
    namespace_weight: float = 1.0
    draft_factor: float = 0.6
    deprecated_factor: float = 0.25


def tokenize(text: str) -> list[str]:
    """Tokenize one text field into weighted-free BM25 tokens.

    English/digit words pass through; each CJK run contributes character
    bigrams (single characters when the run has length 1).

    :param text: raw field text.
    :returns: token list (duplicates preserved — BM25 counts term frequency).
    """
    lowered = text.lower()
    tokens = _WORD_RE.findall(lowered)
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def asset_fields(asset: ToolAsset) -> dict[str, str]:
    """Extract the four indexed fields of one asset.

    :param asset: any-status asset.
    :returns: ``name``/``summary``/``tags``/``namespace`` text fields; the
        namespace is split on ``/`` ``_`` ``-`` so family names match words.
    """
    namespace = asset.namespace.replace("/", " ").replace("_", " ").replace("-", " ")
    return {
        "name": asset.name.replace("_", " ").replace("-", " "),
        "summary": asset.contract.summary,
        "tags": " ".join(asset.classification.tags),
        "namespace": namespace,
    }


def status_factor(status: ToolStatus, config: Bm25Config) -> float | None:
    """Score multiplier per T4.3 status policy.

    :param status: asset lifecycle status.
    :param config: tunables carrying the factors.
    :returns: ``None`` when the asset must be filtered out (``Quarantined``
        or ``Deprecated``; deprecated assets are folded out of retrieval),
        else the multiplier (1.0 for Verified/Recommended/Pending_Artifact).
    """
    if status in (ToolStatus.QUARANTINED, ToolStatus.DEPRECATED):
        return None
    if status is ToolStatus.DRAFT:
        return config.draft_factor
    return 1.0


@dataclass
class _Doc:
    """One indexed document: weighted token Counter + length."""

    fields: dict[str, list[str]]
    length: int


class Bm25Index:
    """In-memory BM25 index over asset field corpora."""

    def __init__(self, config: Bm25Config | None = None) -> None:
        """Create an empty index.

        :param config: BM25 tunables; defaults apply when omitted.
        """
        self.config = config or Bm25Config()
        self._docs: dict[str, _Doc] = {}
        self._df: Counter[str] = Counter()
        self._avg_len: float = 0.0

    def __len__(self) -> int:
        """Number of indexed documents."""
        return len(self._docs)

    def build(self, assets: list[ToolAsset]) -> None:
        """(Re)build the whole index from a candidate list.

        :param assets: assets to index; ``Quarantined``/``Deprecated`` assets are skipped.
        """
        self._docs.clear()
        self._df.clear()
        weights = {
            "name": self.config.name_weight,
            "summary": self.config.summary_weight,
            "tags": self.config.tag_weight,
            "namespace": self.config.namespace_weight,
        }
        total_len = 0
        for asset in assets:
            if asset.status in (ToolStatus.QUARANTINED, ToolStatus.DEPRECATED):
                continue
            fields = asset_fields(asset)
            weighted: dict[str, list[str]] = {}
            doc_len = 0
            seen_terms: set[str] = set()
            for name, weight in weights.items():
                repeat = max(1, int(round(weight)))
                tokens = tokenize(fields.get(name, "")) * repeat
                weighted[name] = tokens
                doc_len += len(tokens)
                seen_terms.update(tokens)
            self._docs[asset.tool_id] = _Doc(fields=weighted, length=doc_len)
            for term in seen_terms:
                self._df[term] += 1
            total_len += doc_len
        self._avg_len = total_len / len(self._docs) if self._docs else 0.0

    def score(self, query: str, tool_id: str) -> float:
        """BM25 score of one document against a query string.

        :param query: raw query text (intent + context entities).
        :param tool_id: indexed document id.
        :returns: the raw BM25 score (0.0 for unknown ids or empty overlap).
        """
        doc = self._docs.get(tool_id)
        if doc is None or self._avg_len <= 0.0:
            return 0.0
        config = self.config
        n = len(self._docs)
        score = 0.0
        for term in set(tokenize(query)):
            tf = sum(doc.fields[name].count(term) for name in doc.fields)
            if tf == 0:
                continue
            df = self._df.get(term, 0)
            idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
            denom = tf + config.k1 * (
                1.0 - config.b + config.b * doc.length / self._avg_len
            )
            score += idf * (tf * (config.k1 + 1.0)) / denom
        return score

    def search(
        self, query: str, top_k: int, exclude_ids: set[str] | None = None
    ) -> list[tuple[str, float]]:
        """Rank documents by BM25 score.

        :param query: raw query text.
        :param top_k: maximum results.
        :param exclude_ids: ids to skip (caller-side policy filtering).
        :returns: ``(tool_id, score)`` pairs sorted by descending score,
            ties broken by tool_id for determinism.
        """
        exclude = exclude_ids or set()
        scored = [
            (tool_id, self.score(query, tool_id))
            for tool_id in self._docs
            if tool_id not in exclude
        ]
        scored = [(tid, s) for tid, s in scored if s > 0.0]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:top_k]
