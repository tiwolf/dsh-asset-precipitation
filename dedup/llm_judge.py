"""Level-3 LLM equivalence judge adapters for the dedup funnel (T3.3).

Two implementations of :class:`core.interfaces.ILlmJudge`:

* :class:`OpenAiCompatibleJudge` sends the candidate and stored asset
  contracts (name, summary, tags, schemas) to an OpenAI-compatible
  ``/chat/completions`` endpoint and parses a strict ``true``/``false``
  verdict. The call itself is wrapped by :class:`dedup.semantic.BoundedLlmJudge`,
  which enforces the hard timeout and daily token budget. Tool assets do not
  retain source code, so the prompt never includes implementation text.
* :class:`SignatureEquivalenceJudge` is a deterministic offline fallback
  used when no LLM endpoint is configured (tests and offline benchmarks). It
  answers ``True`` only when both contracts are equal and the canonical
  structural features show a non-targeted restructure - the same evidence
  the Level-2 veto uses, applied across the full funnel.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from core.interfaces import ILlmJudge
from core.models import ToolAsset
from dedup.structural import (
    canonicalize,
    decode_cfg_signature,
    features,
    overlap,
)

_VERDICT_RE = re.compile(r"\b(true|false|yes|no|merge|distinct)\b", re.IGNORECASE)


def _contract_payload(asset: ToolAsset) -> dict:
    """Contract-level facts shown to the judge (never credentials)."""
    return {
        "name": asset.name,
        "summary": asset.contract.summary,
        "tags": list(asset.classification.tags),
        "protocol": asset.classification.protocol.value,
        "input_schema": asset.contract.input_schema,
        "output_schema": asset.contract.output_schema,
    }


class OpenAiCompatibleJudge(ILlmJudge):
    """Chat-completions judge asking whether two assets are equivalent."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str = "deepseek-chat",
        timeout_sec: float = 2.5,
    ) -> None:
        """Configure the endpoint.

        :param base_url: OpenAI-compatible base (e.g. ``https://api.deepseek.com/v1``).
        :param api_key: bearer token for the endpoint.
        :param model: chat model id.
        :param timeout_sec: per-request socket timeout (bounded by the
            semantic judge's own hard timeout as well).
        """
        self._endpoint = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_sec

    def judge_equivalence(self, candidate: ToolAsset, existing: ToolAsset) -> bool:
        """Ask the model whether ``candidate`` is semantically equivalent.

        :param candidate: newly captured asset.
        :param existing: stored asset already registered at Level 3.
        :returns: ``True`` only when the model explicitly approves a merge.
        :raises RuntimeError: when the endpoint is unreachable or answers
            with a non-JSON / malformed payload (the bounded wrapper turns
            this into a conservative decline).
        """
        prompt = (
            "You judge duplicate tool assets. Answer with ONLY a JSON object "
            '{"merge": true|false, "reason": "short"}. Merge only when both '
            "tools implement the same contract and observable behavior; "
            "renamed variables, equivalent refactors and differently worded "
            "implementations are equivalent. Any behavioral difference "
            "(changed condition, constant, branch, call target or error "
            "handling) is NOT equivalent.\n\n"
            f"EXISTING: {json.dumps(_contract_payload(existing), ensure_ascii=False)}\n"
            f"CANDIDATE: {json.dumps(_contract_payload(candidate), ensure_ascii=False)}\n"
        )
        body = json.dumps(
            {
                "model": self._model,
                "temperature": 0,
                "messages": [
                    {
                        "role": "system",
                        "content": "Return strict JSON only.",
                    },
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            self._endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"LLM judge endpoint unavailable: {exc}") from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("LLM judge response missing choices") from exc
        match = re.search(r"\{.*\}", str(content), re.DOTALL)
        if match is None:
            raise RuntimeError("LLM judge response had no JSON object")
        try:
            verdict = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise RuntimeError("LLM judge response JSON malformed") from exc
        return bool(verdict.get("merge") is True)


class SignatureEquivalenceJudge(ILlmJudge):
    """Deterministic offline judge used without an LLM endpoint configured.

    Merges only when the two assets share name, summary, tags and protocol,
    and their canonical feature groups show a non-targeted restructure: not
    the same skeleton with a low group overlap (which is the targeted-edit
    signature), and the value-constant group still substantially overlaps.
    """

    def judge_equivalence(self, candidate: ToolAsset, existing: ToolAsset) -> bool:
        """Return whether the offline evidence allows a semantic merge.

        :param candidate: newly captured asset.
        :param existing: stored asset already registered at Level 3.
        :returns: ``True`` when contract and structure evidence agree.
        """
        if _contract_payload(candidate) != _contract_payload(existing):
            return False
        sig_a = existing.artifact.cfg_signature
        sig_b = candidate.artifact.cfg_signature
        if not sig_a or not sig_b:
            return False
        try:
            fa = decode_cfg_signature(sig_a)
            fb = decode_cfg_signature(sig_b)
        except ValueError:
            return False
        groups = [g for g in fa if g in fb]
        if "f" not in groups or "c" not in groups:
            # Signatures produced before control-flow/call features existed
            # cannot be judged offline; leave them to the LLM judge.
            return False
        if not (fa["f"] or fb["f"]) or not (fa["c"] or fb["c"]):
            return False
        ovs = {g: overlap(fa[g], fb[g]) for g in groups}
        if ovs["k"] < 0.60:
            return False
        same_skeleton = ovs["n"] >= 0.90
        low = any(ovs[g] < 0.90 for g in groups if g != "n")
        if same_skeleton and low:
            return False
        return True
