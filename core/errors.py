"""Error-code dictionary and failure classification (ARCHITECTURE_CONTRACTS.md §三).

The registry decides two things per error code:

1. **Circuit-breaker ownership** — only ``ERR_TOOL_DEFECT_*`` codes count toward
   the per-tool circuit breaker (3 consecutive distinct tasks quarantines the
   tool). ``ERR_CALLER_INPUT_*`` and ``ERR_EXT_DEP_*`` never count.
2. **Ingestion action (Fail-Close contract)** — ``ERR_SEC_*`` codes block
   ingestion immediately with a security audit entry; gate/engine failures go
   to the dead-letter queue; system errors degrade Fail-Open.

Unknown codes are a contract drift bug and raise at classification time
instead of being silently treated as benign.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ErrorCategory(str, Enum):
    """Failure category mapped from the error-code prefix."""

    TOOL_DEFECT = "ERR_TOOL_DEFECT"
    CALLER_INPUT = "ERR_CALLER_INPUT"
    EXT_DEP = "ERR_EXT_DEP"
    SEC = "ERR_SEC"
    SYS = "ERR_SYS"

    @classmethod
    def from_code(cls, code: str) -> "ErrorCategory":
        """Resolve the category by longest-prefix match against known prefixes.

        :param code: error code, e.g. ``ERR_TOOL_DEFECT_SYNTAX``.
        :raises ErrorCodeRegistryError: when no category prefix matches.
        """
        for member in cls:
            if code.startswith(member.value + "_"):
                return member
        raise ErrorCodeRegistryError(f"no error category prefix for code {code!r}")


class IngestAction(str, Enum):
    """What the ingestion pipeline must do with an event carrying this code."""

    ALLOW = "ALLOW"
    BLOCK = "BLOCK"
    DEAD_LETTER = "DEAD_LETTER"
    DEGRADE_OPEN = "DEGRADE_OPEN"


class FailureMode(str, Enum):
    """Behavior contract attached to a code by ARCHITECTURE_CONTRACTS.md."""

    COUNT_DEFECT_FAILURES = "COUNT_DEFECT_FAILURES"
    RECORD_METRIC_ONLY = "RECORD_METRIC_ONLY"
    RECORD_ENV_STAT = "RECORD_ENV_STAT"
    BLOCK_IMMEDIATE = "BLOCK_IMMEDIATE"
    FAIL_OPEN_DEGRADE = "FAIL_OPEN_DEGRADE"
    DEAD_LETTER = "DEAD_LETTER"
    ROUTE_CREATE_NEW = "ROUTE_CREATE_NEW"


@dataclass(frozen=True)
class ErrorCodeSpec:
    """Static contract of one error code.

    Attributes mirror the error-code dictionary table in ARCHITECTURE_CONTRACTS.md.
    """

    code: str
    category: ErrorCategory
    summary: str
    counts_toward_circuit_breaker: bool
    ingest_action: IngestAction
    failure_mode: FailureMode


class ErrorCodeRegistryError(ValueError):
    """Raised when a code has no registered spec or category prefix (contract drift)."""


#: The 17 concrete codes from ARCHITECTURE_CONTRACTS.md §三.
ERROR_CODES: dict[str, ErrorCodeSpec] = {
    spec.code: spec
    for spec in [
        # --- Tool defects: the tool itself is broken (circuit-breaker counted) ---
        ErrorCodeSpec(
            code="ERR_TOOL_DEFECT_SYNTAX",
            category=ErrorCategory.TOOL_DEFECT,
            summary="Generated code failed to parse or compile (syntax error).",
            counts_toward_circuit_breaker=True,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.COUNT_DEFECT_FAILURES,
        ),
        ErrorCodeSpec(
            code="ERR_TOOL_DEFECT_IMPORT",
            category=ErrorCategory.TOOL_DEFECT,
            summary="Import of a declared dependency failed inside the tool runtime.",
            counts_toward_circuit_breaker=True,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.COUNT_DEFECT_FAILURES,
        ),
        ErrorCodeSpec(
            code="ERR_TOOL_DEFECT_SCHEMA_MISMATCH",
            category=ErrorCategory.TOOL_DEFECT,
            summary="Observed output violates the declared output_schema.",
            counts_toward_circuit_breaker=True,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.COUNT_DEFECT_FAILURES,
        ),
        # --- Caller input errors: never counted, never quarantined ---
        ErrorCodeSpec(
            code="ERR_CALLER_INPUT_INVALID_ARG",
            category=ErrorCategory.CALLER_INPUT,
            summary="Caller supplied an invalid argument value.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.RECORD_METRIC_ONLY,
        ),
        ErrorCodeSpec(
            code="ERR_CALLER_INPUT_FILE_NOT_FOUND",
            category=ErrorCategory.CALLER_INPUT,
            summary="Referenced input file does not exist.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.RECORD_METRIC_ONLY,
        ),
        # --- External dependency failures: environment, not the tool ---
        ErrorCodeSpec(
            code="ERR_EXT_DEP_TIMEOUT",
            category=ErrorCategory.EXT_DEP,
            summary="Backing service or network call timed out.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.RECORD_ENV_STAT,
        ),
        ErrorCodeSpec(
            code="ERR_EXT_DEP_5XX",
            category=ErrorCategory.EXT_DEP,
            summary="Backing service returned a 5xx-class error.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.RECORD_ENV_STAT,
        ),
        ErrorCodeSpec(
            code="ERR_EXT_DEP_MISSING_ENV",
            category=ErrorCategory.EXT_DEP,
            summary="Required environment variable (e.g. redacted secret) is not set.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.RECORD_ENV_STAT,
        ),
        # --- Security violations: Fail-Close, immediate block + audit ---
        ErrorCodeSpec(
            code="ERR_SEC_SECRET_LEAK",
            category=ErrorCategory.SEC,
            summary="Hardcoded secret survived sanitization or leaked at runtime.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.BLOCK,
            failure_mode=FailureMode.BLOCK_IMMEDIATE,
        ),
        ErrorCodeSpec(
            code="ERR_SEC_DANGEROUS_CMD",
            category=ErrorCategory.SEC,
            summary="Dangerous command pattern detected (rm -rf, reverse shell, ...).",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.BLOCK,
            failure_mode=FailureMode.BLOCK_IMMEDIATE,
        ),
        ErrorCodeSpec(
            code="ERR_SEC_UNAUTHORIZED",
            category=ErrorCategory.SEC,
            summary="Caller or asset lacks the required RBAC/visibility permission.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.BLOCK,
            failure_mode=FailureMode.BLOCK_IMMEDIATE,
        ),
        # --- System errors: Fail-Open degradation or dead-lettering ---
        ErrorCodeSpec(
            code="ERR_SYS_VECTOR_TIMEOUT",
            category=ErrorCategory.SYS,
            summary="Vector/semantic tier exceeded its latency budget; degrade to BM25.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.DEGRADE_OPEN,
            failure_mode=FailureMode.FAIL_OPEN_DEGRADE,
        ),
        ErrorCodeSpec(
            code="ERR_SYS_STORAGE_DOWN",
            category=ErrorCategory.SYS,
            summary="Metadata DB or snapshot store unreachable; Fail-Open.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.DEGRADE_OPEN,
            failure_mode=FailureMode.FAIL_OPEN_DEGRADE,
        ),
        ErrorCodeSpec(
            code="ERR_GATE_UNAVAILABLE",
            category=ErrorCategory.SYS,
            summary="Sanitization/security gate engine failed or timed out; never ingest.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.DEAD_LETTER,
            failure_mode=FailureMode.DEAD_LETTER,
        ),
        ErrorCodeSpec(
            code="ERR_DEDUP_JUDGE_TIMEOUT",
            category=ErrorCategory.SYS,
            summary="LLM equivalence judge exceeded budget; conservatively create new asset.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.ROUTE_CREATE_NEW,
        ),
        # --- Preflight retrieval failure: empty injection, degraded flag ---
        ErrorCodeSpec(
            code="ERR_PREFLIGHT_ALL_DEPS_DOWN",
            category=ErrorCategory.SYS,
            summary="Every retrieval dependency is down; return empty degraded response.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.DEGRADE_OPEN,
            failure_mode=FailureMode.FAIL_OPEN_DEGRADE,
        ),
        ErrorCodeSpec(
            code="ERR_MOUNT_SOURCE_UNAVAILABLE",
            category=ErrorCategory.SYS,
            summary="Snapshot artifact or MCP endpoint unreachable during lazy mount.",
            counts_toward_circuit_breaker=False,
            ingest_action=IngestAction.ALLOW,
            failure_mode=FailureMode.RECORD_METRIC_ONLY,
        ),
    ]
}

#: Fallback spec for a code inside a known family that has no concrete entry
#: (e.g. a future ``ERR_TOOL_DEFECT_*`` variant). Unknown families raise.
_FAMILY_DEFAULTS: dict[ErrorCategory, ErrorCodeSpec] = {
    ErrorCategory.TOOL_DEFECT: ErrorCodeSpec(
        code="",
        category=ErrorCategory.TOOL_DEFECT,
        summary="Unclassified tool defect.",
        counts_toward_circuit_breaker=True,
        ingest_action=IngestAction.ALLOW,
        failure_mode=FailureMode.COUNT_DEFECT_FAILURES,
    ),
    ErrorCategory.CALLER_INPUT: ErrorCodeSpec(
        code="",
        category=ErrorCategory.CALLER_INPUT,
        summary="Unclassified caller input error.",
        counts_toward_circuit_breaker=False,
        ingest_action=IngestAction.ALLOW,
        failure_mode=FailureMode.RECORD_METRIC_ONLY,
    ),
    ErrorCategory.EXT_DEP: ErrorCodeSpec(
        code="",
        category=ErrorCategory.EXT_DEP,
        summary="Unclassified external dependency failure.",
        counts_toward_circuit_breaker=False,
        ingest_action=IngestAction.ALLOW,
        failure_mode=FailureMode.RECORD_ENV_STAT,
    ),
    ErrorCategory.SEC: ErrorCodeSpec(
        code="",
        category=ErrorCategory.SEC,
        summary="Unclassified security violation.",
        counts_toward_circuit_breaker=False,
        ingest_action=IngestAction.BLOCK,
        failure_mode=FailureMode.BLOCK_IMMEDIATE,
    ),
    ErrorCategory.SYS: ErrorCodeSpec(
        code="",
        category=ErrorCategory.SYS,
        summary="Unclassified system failure.",
        counts_toward_circuit_breaker=False,
        ingest_action=IngestAction.DEGRADE_OPEN,
        failure_mode=FailureMode.FAIL_OPEN_DEGRADE,
    ),
}


def classify_error(code: str) -> ErrorCodeSpec:
    """Resolve the static contract for an error code.

    Resolution order: exact registered code, then family prefix default, then
    :class:`ErrorCodeRegistryError`. Never invent benign behavior for unknown
    codes — the contract must fail loud.

    :param code: error code string, e.g. ``"ERR_SEC_SECRET_LEAK"``.
    :returns: the registered :class:`ErrorCodeSpec` (family default when no
        concrete entry exists).
    :raises ErrorCodeRegistryError: when the code matches no known family.
    """
    if not isinstance(code, str) or not code:
        raise ErrorCodeRegistryError(f"error code must be a non-empty string, got {code!r}")
    spec = ERROR_CODES.get(code)
    if spec is not None:
        return spec
    category = ErrorCategory.from_code(code)
    default = _FAMILY_DEFAULTS[category]
    return ErrorCodeSpec(
        code=code,
        category=default.category,
        summary=default.summary,
        counts_toward_circuit_breaker=default.counts_toward_circuit_breaker,
        ingest_action=default.ingest_action,
        failure_mode=default.failure_mode,
    )


class PrecipitationError(Exception):
    """Runtime failure carrying a registered error code and its contract spec.

    :param code: registered error code, e.g. ``"ERR_SYS_STORAGE_DOWN"``.
    :param detail: human-readable context; must never contain secret plaintext.
    """

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.spec = classify_error(code)
        self.code = self.spec.code
        self.detail = detail
        message = f"[{self.code}] {self.spec.summary}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)

    @property
    def counts_toward_circuit_breaker(self) -> bool:
        """True only for ``ERR_TOOL_DEFECT_*`` family codes."""
        return self.spec.counts_toward_circuit_breaker