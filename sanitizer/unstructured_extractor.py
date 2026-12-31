"""T2.1b unstructured script context stripping and parameterization.

``cli_script`` (shell) and ``dsl_rule`` payloads often arrive as raw scripts
with hard-coded execution context baked in: temporary paths (``/tmp/task_x``),
task ids, endpoint URLs, batch dates and worker counts. This module turns
those literals into named ``${VAR}`` placeholders plus a JSON Schema
``input_schema``, in two modes (PHASE2_PHASE3_PROMPTS.md Session 5):

* **deterministic rule matching** (default, P95 < 200 ms): an ordered regex
  rule set classifies and rewrites each literal;
* **async LLM-assisted parameterization** (opt-in, P95 < 3 s): a pluggable
  :class:`LLMParameterizer` adapter proposes additional bindings; any
  adapter failure or deadline overrun falls back to the deterministic
  result instead of failing the pipeline.

Scripts whose behavior is bound to one host (interactive prompts, privileged
operations, fixed host mounts) cannot be parameterized safely: they are
discarded with a structured reason code instead of producing a broken asset.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, runtime_checkable
from typing import Protocol as TypingProtocol

from pydantic import ConfigDict, Field

from core.models import Protocol, RawPayload, StrictModel
from sanitizer.extractor import ExtractionError


class DiscardReason:
    """Structured reason codes for unparameterizable scripts."""

    INTERACTIVE_INPUT = "interactive_input"
    HOST_MOUNT = "host_mount"
    PRIVILEGED_OP = "privileged_op"
    UNSUPPORTED_PROTOCOL = "unsupported_protocol"


#: Discard patterns checked before any rewriting (strong host binding).
_DISCARD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (DiscardReason.INTERACTIVE_INPUT, re.compile(r"\binput\s*\(|\bread\s+-[a-z]*p\b|\bselect\s+[A-Z_]+\b")),
    (DiscardReason.PRIVILEGED_OP, re.compile(r"\bsudo\b|\brunas\b|\bmkfs\b|\bchmod\s+777\b|\breg\s+add\b")),
    (
        DiscardReason.HOST_MOUNT,
        re.compile(
            r"/mnt/[a-z]|/etc/(?:passwd|shadow|sudoers)|HKEY_LOCAL_MACHINE"
            r"|C:\\Windows\\System32"
            # User home directories (POSIX and Windows) are host-bound; the
            # Windows AppData\Local\Temp subtree is the parameterizable temp
            # area and is intentionally excluded here.
            r"|/home/[^/\s\"']+/|/Users/[^/\s\"']+/|/root/"
            r"|C:\\Users\\[^\\\s\"']+\\(?!AppData\\Local\\Temp\\)"
        ),
    ),
)

#: Deterministic literal rules, applied in order; first match wins per span.
_PARAMETER_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    # (kind, variable base name, pattern)
    ("task_id", "TASK_ID", re.compile(r"\btask_\d{2,}\b")),
    ("temp_path", "TEMP_PATH", re.compile(
        r"(?:/tmp/|/var/tmp/|\$TMPDIR/|%TEMP%\\)[\w./\\-]+|"
        r"[A-Za-z]:\\Users\\[^\\]+\\AppData\\Local\\Temp\\[\w\\.-]+"
    )),
    ("endpoint_url", "ENDPOINT_URL", re.compile(r"https?://[^\s'\"`]+")),
    ("host_port", "HOST_PORT", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}\b")),
    ("batch_date", "BATCH_DATE", re.compile(r"\b20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b")),
    ("data_path", "DATA_PATH", re.compile(r"(?:/data/|/output/)[\w./-]+")),
    # Numeric CLI flags with literal values: `--workers 8`, `--timeout 300`.
    ("numeric_flag", "NUM_", re.compile(r"(--?[a-z][a-z0-9-]*)\s+(\d+(?:\.\d+)?)")),
)

#: Schema type per literal kind.
_KIND_SCHEMA_TYPE: dict[str, str] = {
    "task_id": "string",
    "temp_path": "string",
    "endpoint_url": "string",
    "host_port": "string",
    "batch_date": "string",
    "data_path": "string",
    "numeric_flag": "integer",
}


@dataclass
class ParameterBinding:
    """One parameterized literal and its occurrences."""

    name: str
    kind: str
    occurrences: list[str] = field(default_factory=list)
    schema_type: str = "string"

    @property
    def example(self) -> str:
        """First observed literal, used as the schema example."""
        return self.occurrences[0] if self.occurrences else ""


@dataclass(frozen=True)
class UnstructuredResult:
    """Outcome of parameterizing one unstructured payload."""

    parameterized_script: str | None
    input_schema: dict[str, Any]
    bindings: list[ParameterBinding]
    discarded: bool
    discard_reason: str | None
    mode: str  # "deterministic" | "llm_assisted"
    llm_fallback: bool = False
    elapsed_ms: float = 0.0


@runtime_checkable
class LLMParameterizer(TypingProtocol):
    """Pluggable LLM adapter proposing extra parameter bindings."""

    def parameterize(self, script: str, deadline: float) -> dict[str, Any]:
        """Return ``{"parameters": {NAME: {"type":..., "example":...}}}``.

        :param script: the deterministic-parameterized script text.
        :param deadline: monotonic deadline; implementations must respect it.
        :raises TimeoutError: when the deadline would be exceeded.
        """
        ...


class MockLLMParameterizer:
    """Deterministic test adapter: harvests ``# PARAM: NAME=type=value`` lines.

    Lets tests exercise the LLM-assist merge path without a network, and
    keeps the benchmark hermetic.
    """

    _LINE = re.compile(r"#\s*PARAM:\s*([A-Z][A-Z0-9_]*)\s*=\s*(string|integer|number|boolean)\s*=\s*(\S+)")

    def parameterize(self, script: str, deadline: float) -> dict[str, Any]:
        """Collect marker-comment parameters; fail if the deadline passed."""
        if time.monotonic() > deadline:
            raise TimeoutError("mock LLM parameterizer deadline exceeded")
        parameters: dict[str, Any] = {}
        for match in self._LINE.finditer(script):
            name, schema_type, example = match.groups()
            parameters[name] = {"type": schema_type, "example": example}
        return {"parameters": parameters}


class RealLLMParameterizer:
    """Adapter around a caller-supplied sync completion callable.

    The callable receives the prompt text and must return the JSON object
    ``{"parameters": {...}}`` within the deadline; anything else (bad JSON,
    missing keys, timeout) raises and the caller falls back deterministically.
    """

    def __init__(self, complete: Any) -> None:
        """Bind the completion callable.

        :param complete: ``fn(prompt: str) -> str`` returning JSON.
        """
        self._complete = complete

    def parameterize(self, script: str, deadline: float) -> dict[str, Any]:
        """Run the completion callable and validate its JSON envelope."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("LLM parameterizer deadline exceeded")
        prompt = (
            "Parameterize this script. Return JSON "
            '{"parameters": {NAME: {"type": "...", "example": "..."}}}.\n'
            + script
        )
        raw = self._complete(prompt)
        if not isinstance(raw, str):
            raise ValueError("LLM parameterizer returned non-text")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("parameters"), dict):
            raise ValueError("LLM parameterizer response missing parameters object")
        return parsed


class UnstructuredConfig(StrictModel):
    """Tunable knobs of the unstructured extractor (cordis.yml-overridable)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enable_llm: bool = Field(default=False, description="Opt-in LLM-assisted mode.")
    llm_timeout_s: float = Field(default=3.0, gt=0, description="LLM assist budget.")
    max_bindings: int = Field(default=32, ge=1, description="Cap on generated parameters.")


class UnstructuredExtractor:
    """Parameterize raw ``cli_script`` / ``dsl_rule`` payloads (T2.1b)."""

    def __init__(
        self,
        config: UnstructuredConfig | None = None,
        llm: LLMParameterizer | None = None,
    ) -> None:
        """Create the extractor.

        :param config: tunable knobs (LLM opt-in, timeout, binding cap).
        :param llm: optional LLM adapter used when ``config.enable_llm``.
        """
        self.config = config or UnstructuredConfig()
        self._llm = llm

    # -- public API -------------------------------------------------------------

    def process(self, payload: RawPayload) -> UnstructuredResult:
        """Strip execution context and parameterize one raw script.

        :param payload: captured payload; only ``cli_script``/``dsl_rule``
            raw text is accepted (JSON configs go through T2.1a instead).
        :returns: parameterized script + schema, or a discard with reason.
        :raises ExtractionError: for unsupported protocols or JSON configs
            (which belong to the structured extractor).
        """
        started = time.perf_counter()
        if payload.protocol not in (Protocol.CLI_SCRIPT, Protocol.DSL_RULE):
            raise ExtractionError(
                f"unstructured extractor handles cli_script/dsl_rule, "
                f"got {payload.protocol.value}"
            )
        script = payload.code_or_config
        try:
            json.loads(script)
        except json.JSONDecodeError:
            pass  # raw script: the T2.1b domain
        else:
            raise ExtractionError(
                "payload is a JSON config; use AssetExtractor (T2.1a) for it"
            )

        for reason, pattern in _DISCARD_PATTERNS:
            if pattern.search(script):
                return UnstructuredResult(
                    parameterized_script=None,
                    input_schema={},
                    bindings=[],
                    discarded=True,
                    discard_reason=reason,
                    mode="deterministic",
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                )

        bindings, parameterized = self._apply_rules(script)
        mode = "deterministic"
        fallback = False
        if self.config.enable_llm and self._llm is not None:
            deadline = time.monotonic() + self.config.llm_timeout_s
            try:
                extra = self._llm.parameterize(parameterized, deadline)
                bindings = self._merge_llm(bindings, extra)
                mode = "llm_assisted"
            except Exception:
                # LLM assist is best-effort: never fail the pipeline on it.
                fallback = True

        schema = self._build_schema(bindings)
        return UnstructuredResult(
            parameterized_script=parameterized,
            input_schema=schema,
            bindings=bindings,
            discarded=False,
            discard_reason=None,
            mode=mode,
            llm_fallback=fallback,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    # -- internals ----------------------------------------------------------------

    def _apply_rules(self, script: str) -> tuple[list[ParameterBinding], str]:
        """Run the deterministic rule set over one script."""
        bindings: list[ParameterBinding] = []
        by_value: dict[str, ParameterBinding] = {}
        result = script
        for kind, base, pattern in _PARAMETER_RULES:
            if kind == "numeric_flag":
                result = self._apply_numeric_rule(result, bindings, by_value)
                continue
            for match in list(pattern.finditer(result)):
                literal = match.group(0)
                if literal in by_value:
                    binding = by_value[literal]
                    binding.occurrences.append(literal)
                else:
                    if len(bindings) >= self.config.max_bindings:
                        continue
                    name = self._unique_name(base, by_value)
                    binding = ParameterBinding(
                        name=name, kind=kind, occurrences=[literal],
                        schema_type=_KIND_SCHEMA_TYPE[kind],
                    )
                    bindings.append(binding)
                    by_value[literal] = binding
            result = pattern.sub(
                lambda m, bv=by_value: "${" + bv[m.group(0)].name + "}"
                if m.group(0) in bv else m.group(0),
                result,
            )
        return bindings, result

    def _apply_numeric_rule(
        self,
        script: str,
        bindings: list[ParameterBinding],
        by_value: dict[str, ParameterBinding],
    ) -> str:
        """Parameterize ``--flag 123`` literals as integer bindings."""
        def replace(match: re.Match[str]) -> str:
            flag, value = match.group(1), match.group(2)
            literal = f"{flag} {value}"
            if literal in by_value:
                return literal  # already parameterized on a previous pass
            if len(bindings) >= self.config.max_bindings:
                return match.group(0)
            name = self._unique_name("NUM_" + flag.lstrip("-").upper().replace("-", "_"), by_value)
            by_value[literal] = ParameterBinding(
                name=name, kind="numeric_flag", occurrences=[value], schema_type="integer",
            )
            bindings.append(by_value[literal])
            return f"{flag} ${{{name}}}"

        pattern = _PARAMETER_RULES[-1][2]
        return pattern.sub(replace, script)

    @staticmethod
    def _unique_name(base: str, by_value: dict[str, ParameterBinding]) -> str:
        """Derive a unique variable name, suffixing on collision."""
        name = base
        index = 2
        while any(b.name == name for b in by_value.values()):
            name = f"{base}_{index}"
            index += 1
        return name

    def _merge_llm(
        self,
        bindings: list[ParameterBinding],
        extra: dict[str, Any],
    ) -> list[ParameterBinding]:
        """Merge LLM-proposed parameters into the deterministic bindings."""
        known = {b.name for b in bindings}
        for name, spec in (extra.get("parameters") or {}).items():
            if name in known or len(bindings) >= self.config.max_bindings:
                continue
            if not isinstance(spec, dict):
                continue
            schema_type = str(spec.get("type", "string"))
            example = str(spec.get("example", ""))
            bindings.append(
                ParameterBinding(
                    name=str(name), kind="llm", occurrences=[example],
                    schema_type=schema_type if schema_type in
                    ("string", "integer", "number", "boolean") else "string",
                )
            )
            known.add(str(name))
        return bindings

    @staticmethod
    def _build_schema(bindings: list[ParameterBinding]) -> dict[str, Any]:
        """Render the input_schema from the collected bindings."""
        properties: dict[str, Any] = {}
        for binding in bindings:
            entry: dict[str, Any] = {"type": binding.schema_type}
            if binding.example:
                entry["example"] = binding.example
            entry["x-literal-kind"] = binding.kind
            properties[binding.name] = entry
        return {"type": "object", "properties": properties}
