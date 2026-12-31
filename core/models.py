"""Core data models frozen from ``integrations/docs/ARCHITECTURE_CONTRACTS.md`` (v2.0).

Every model mirrors the contract JSON payloads field-for-field. Validation is
strict (``extra="forbid"``) so contract drift fails loud at parse time instead
of silently corrupting the pipeline. Result types exchanged between pipeline
modules (``EnqueueResult``, ``SanitizeResult``, ``SmokeTestResult``,
``DeduplicationDecision``, ``MountHandle``, ...) live here too, because the
interfaces in :mod:`core.interfaces` reference them.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: Genesis value of the audit hash chain (no predecessor record).
GENESIS_HASH = "0" * 64

#: Hard token budget for the whole preflight injection payload (GOAL.md red line).
PREFLIGHT_TOTAL_TOKEN_BUDGET = 2000

#: Hard token budget for a single tool's compact schema injection (GOAL.md red line).
PREFLIGHT_PER_TOOL_TOKEN_BUDGET = 400


class StrictModel(BaseModel):
    """Base config: reject unknown fields so contract drift fails loud."""

    model_config = ConfigDict(extra="forbid")


class ToolStatus(str, Enum):
    """Asset lifecycle status (ARCHITECTURE_CONTRACTS.md §1 enum constraints)."""

    PENDING_ARTIFACT = "Pending_Artifact"
    DRAFT = "Draft"
    VERIFIED = "Verified"
    RECOMMENDED = "Recommended"
    QUARANTINED = "Quarantined"
    DEPRECATED = "Deprecated"


class Visibility(str, Enum):
    """Who may retrieve and mount the asset."""

    PRIVATE = "private"
    TEAM = "team"
    ORG = "org"


class Protocol(str, Enum):
    """Protocol stack of the underlying tool artifact."""

    NATIVE_PYTHON = "native_python"
    CLI_SCRIPT = "cli_script"
    HTTP_WRAPPER = "http_wrapper"
    MCP_TOOL = "mcp_tool"
    DSL_RULE = "dsl_rule"


class UserRole(str, Enum):
    """RBAC roles (T6.1): Member sees assets, Maintainer additionally governs."""

    MEMBER = "Member"
    MAINTAINER = "Maintainer"


class EventPriority(str, Enum):
    """Backpressure priority of a precipitation event.

    Eviction order when the queue is full: ``LOW`` first, then ``DUPLICATE``,
    ``HIGH`` last (ARCHITECTURE_CONTRACTS.md §二.1).
    """

    LOW = "LOW"
    DUPLICATE = "DUPLICATE"
    HIGH = "HIGH"

    @property
    def eviction_rank(self) -> int:
        """Lower rank is evicted first."""
        return {"LOW": 0, "DUPLICATE": 1, "HIGH": 2}[self.value]


class ExecutionStatus(str, Enum):
    """Execution outcome observed for a tool invocation."""

    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    ERROR = "ERROR"


class DedupAction(str, Enum):
    """Decision emitted by the three-level dedup funnel (T3.x)."""

    ACTION_REUSE_INC = "ACTION_REUSE_INC"
    ACTION_UPGRADE_MINOR = "ACTION_UPGRADE_MINOR"
    ACTION_CANDIDATE_MERGE = "ACTION_CANDIDATE_MERGE"
    ACTION_CREATE_NEW = "ACTION_CREATE_NEW"

    @property
    def is_duplicate(self) -> bool:
        """True when the decision merges into an existing asset family."""
        return self in {
            DedupAction.ACTION_REUSE_INC,
            DedupAction.ACTION_UPGRADE_MINOR,
            DedupAction.ACTION_CANDIDATE_MERGE,
        }


class SanitizeStatus(str, Enum):
    """Outcome of the sanitization gate (Fail-Close contract)."""

    PASS = "PASS"
    BLOCKED = "BLOCKED"
    NEED_MANUAL = "NEED_MANUAL"


class MountStatus(str, Enum):
    """Outcome of a lazy-mount attempt (T5.2)."""

    MOUNTED = "MOUNTED"
    FAILED = "FAILED"


class ServiceHealth(str, Enum):
    """Probe state of one backing service (T6.5 health probe)."""

    UP = "up"
    DEGRADED = "degraded"
    DOWN = "down"
    UNKNOWN = "unknown"


class ReviewEventType(str, Enum):
    """The four human-review event classes (T6.6)."""

    NEW_TOOL_LABELS_PENDING = "NEW_TOOL_LABELS_PENDING"
    MERGE_CANDIDATE_CONFIRM = "MERGE_CANDIDATE_CONFIRM"
    REDACT_REVERT_REQUEST = "REDACT_REVERT_REQUEST"
    BREAKER_ALERT = "BREAKER_ALERT"


# ---------------------------------------------------------------------------
# ToolAsset and nested models
# ---------------------------------------------------------------------------


class ToolClassification(StrictModel):
    """Domain/protocol classification tags of a tool asset."""

    domain: str = Field(min_length=1, description="Capability domain, e.g. data_processing.")
    protocol: Protocol
    tags: list[str] = Field(default_factory=list)


class ToolContract(StrictModel):
    """Function contract: summary plus JSON Schema input/output definitions."""

    summary: str = Field(min_length=1, description="Functional summary, <= 150 tokens (T2.3).")
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]

    @model_validator(mode="after")
    def _required_subset_of_properties(self) -> "ToolContract":
        for schema in (self.input_schema, self.output_schema):
            properties = schema.get("properties")
            required = schema.get("required")
            if isinstance(properties, dict) and isinstance(required, list):
                missing = [key for key in required if key not in properties]
                if missing:
                    raise ValueError(f"required keys not present in properties: {missing}")
        return self


class ToolRuntime(StrictModel):
    """Execution runtime requirements of a tool asset."""

    language: str = Field(min_length=1)
    runtime_version: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    required_env_vars: list[str] = Field(
        default_factory=list,
        description="Env vars registered automatically when secrets were redacted (T2.2).",
    )
    timeout_sec: int = Field(default=30, gt=0)


class ArtifactRef(StrictModel):
    """Snapshot artifact location and fingerprints."""

    artifact_uri: str = Field(min_length=1)
    ast_sha256: str = Field(description="SHA-256 of the normalized AST + schema + dependencies.")

    @field_validator("ast_sha256")
    @classmethod
    def _sha256_hex(cls, value: str) -> str:
        if not _SHA256_RE.match(value):
            raise ValueError("ast_sha256 must be 64 lowercase hex characters")
        return value

    cfg_signature: str | None = Field(
        default=None, description="LSH signature of the control-flow graph (T3.2)."
    )
    embedding_model: str | None = Field(
        default=None, description="Embedding model used for summary_vector (T4.3)."
    )


class ToolMetrics(StrictModel):
    """Usage counters maintained by the registry (T4.x / T6.3 / T6.4)."""

    hit_count: int = Field(default=0, ge=0, description="Times surfaced by retrieval/injection.")
    invoke_count: int = Field(default=0, ge=0)
    success_count: int = Field(default=0, ge=0)
    consecutive_defect_failures: int = Field(
        default=0,
        ge=0,
        description="Consecutive distinct-task ERR_TOOL_DEFECT_* failures (breaker input).",
    )
    avg_latency_ms: float | None = Field(default=None, ge=0)
    last_used_at: datetime | None = None


class AuditMeta(StrictModel):
    """Provenance timestamps carried by every asset."""

    source_task_id: str | None = None
    created_at: datetime
    updated_at: datetime


class ToolAsset(StrictModel):
    """Central tool-asset entity spanning ingestion, retrieval, injection and governance."""

    tool_id: str = Field(pattern=r"^ast_.+", description="Branded asset id, e.g. ast_9f8e7d6c5b4a.")
    namespace: str = Field(description="team/project style namespace, e.g. team_data/proj_etl.")
    name: str = Field(min_length=1, max_length=128)
    version: str = Field(description="SemVer X.Y.Z.")
    parent_version: str | None = None
    status: ToolStatus = ToolStatus.DRAFT
    visibility: Visibility = Visibility.TEAM
    owner_id: str = Field(min_length=1)
    maintainer_group: str = Field(min_length=1)
    classification: ToolClassification
    contract: ToolContract
    runtime: ToolRuntime
    artifact: ArtifactRef
    metrics: ToolMetrics = Field(default_factory=ToolMetrics)
    audit_meta: AuditMeta

    @field_validator("version", "parent_version")
    @classmethod
    def _semver(cls, value: str | None) -> str | None:
        if value is not None and not _SEMVER_RE.match(value):
            raise ValueError(f"version must be semver X.Y.Z, got {value!r}")
        return value

    @field_validator("namespace")
    @classmethod
    def _namespace(cls, value: str) -> str:
        if not value or value.startswith("/") or value.endswith("/") or "//" in value:
            raise ValueError(f"invalid namespace {value!r}")
        return value


# ---------------------------------------------------------------------------
# Trajectory capture (T1.1) and buffering (T1.3)
# ---------------------------------------------------------------------------


class ToolExecutionTrace(StrictModel):
    """One observed tool execution handed to :meth:`ITraceInterceptor.on_tool_executed`."""

    task_id: str = Field(min_length=1)
    session_id: str | None = None
    user_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    protocol: Protocol
    code_or_config: str
    observed_inputs: list[dict[str, Any]] = Field(default_factory=list)
    observed_outputs: list[dict[str, Any]] = Field(default_factory=list)
    execution_status: ExecutionStatus
    execution_duration_ms: int | None = Field(default=None, ge=0)
    namespace_hint: str | None = None
    is_newly_generated: bool = False
    explicit_registrable: bool = False
    same_task_invoke_count: int = Field(default=1, ge=1)
    timestamp: datetime | None = None


class EventContext(StrictModel):
    """Trigger-criteria context attached to a precipitation event (T1.2)."""

    task_id: str = Field(min_length=1)
    session_id: str | None = None
    user_id: str = Field(min_length=1)
    namespace_hint: str | None = None
    is_newly_generated: bool = False
    explicit_registrable: bool = False
    same_task_invoke_count: int = Field(default=1, ge=1)


class RawPayload(StrictModel):
    """Captured tool code/config plus observed IO of one execution."""

    protocol: Protocol
    tool_name: str = Field(min_length=1)
    code_or_config: str
    observed_inputs: list[dict[str, Any]] = Field(default_factory=list)
    observed_outputs: list[dict[str, Any]] = Field(default_factory=list)
    execution_status: ExecutionStatus
    execution_duration_ms: int | None = Field(default=None, ge=0)


class PrecipitationEvent(StrictModel):
    """Async buffering unit produced by the interceptor and consumed by T2.x."""

    event_id: str = Field(pattern=r"^evt_.+")
    schema_version: str = "1.0"
    timestamp: datetime
    priority: EventPriority
    context: EventContext
    raw_payload: RawPayload


class EnqueueResult(StrictModel):
    """Result of :meth:`ITraceInterceptor.enqueue` including backpressure evictions."""

    accepted: bool
    reason: str | None = Field(
        default=None, description="Structured reason code when rejected or evicted elsewhere."
    )
    event_id: str | None = None
    queue_depth: int = Field(default=0, ge=0)
    evicted_event_ids: list[str] = Field(
        default_factory=list, description="Event ids evicted to make room under backpressure."
    )


# ---------------------------------------------------------------------------
# Sanitization / smoke results (T2.x)
# ---------------------------------------------------------------------------


class SecretHitMeta(StrictModel):
    """Metadata about one redacted secret. Never carries the plaintext."""

    rule_id: str = Field(min_length=1)
    sample_hash: str = Field(description="SHA-256 of the matched plaintext, hex digest.")
    placeholder: str = Field(description="Replacement placeholder, e.g. ${TOOL_FOO_API_KEY}.")
    location: str = Field(description="Where the hit occurred, e.g. 'code:12' or 'headers.Authorization'.")

    @field_validator("sample_hash")
    @classmethod
    def _sha256_hex(cls, value: str) -> str:
        if not _SHA256_RE.match(value):
            raise ValueError("sample_hash must be 64 lowercase hex characters")
        return value


class SanitizeResult(StrictModel):
    """Output of :meth:`ISanitizationGate.normalize_and_sanitize` (Fail-Close)."""

    status: SanitizeStatus
    normalized_asset: ToolAsset | None = None
    replaced_secrets: list[SecretHitMeta] = Field(default_factory=list)
    block_reason: str | None = None
    error_code: str | None = Field(
        default=None,
        description="Set to ERR_GATE_UNAVAILABLE when the engine itself failed (BLOCKED).",
    )


class SmokeTestResult(StrictModel):
    """Output of :meth:`ISanitizationGate.run_sandbox_smoke` (T2.4)."""

    passed: bool
    status_after: ToolStatus = Field(
        description="Verified on pass; Draft on timeout/non-environment error."
    )
    exit_code: int | None = None
    duration_ms: float | None = Field(default=None, ge=0)
    security_hit: bool = Field(
        default=False, description="True when a security rule fired: discard + security alert."
    )
    detail: str | None = None


# ---------------------------------------------------------------------------
# Dedup (T3.x)
# ---------------------------------------------------------------------------


class DeduplicationDecision(StrictModel):
    """Decision of one funnel level (or the funnel router as a whole)."""

    action: DedupAction
    level: int | None = Field(
        default=None, ge=1, le=3, description="Funnel level that produced the decision."
    )
    matched_tool_id: str | None = None
    matched_version: str | None = None
    score: float | None = Field(default=None, description="Similarity score when level >= 2.")
    reason: str | None = None


class JudgeVerdict(StrictModel):
    """LLM equivalence judgment used at funnel level 3 (T3.3)."""

    equivalent: bool
    contract_compatible: bool
    reason: str | None = None


# ---------------------------------------------------------------------------
# Preflight retrieval and injection (T4.x / T5.1)
# ---------------------------------------------------------------------------


class PreflightRequest(StrictModel):
    """Task-initialization retrieval request (ARCHITECTURE_CONTRACTS.md §二.4)."""

    task_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    user_namespaces: list[str] = Field(default_factory=list)
    prompt_intent: str = Field(min_length=1)
    context_entities: list[str] = Field(default_factory=list)
    top_k: int = Field(default=5, ge=1)
    max_budget_tokens: int = Field(default=PREFLIGHT_TOTAL_TOKEN_BUDGET, ge=1)


class InjectedTool(StrictModel):
    """One lightweight tool entry injected into the agent context (<= 400 tokens)."""

    tool_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: str
    status: ToolStatus
    is_exploration_slot: bool = False
    score: float
    compact_schema: dict[str, Any]


class PreflightResponse(StrictModel):
    """Retrieval/injection response; empty + degraded=True on total failure (Fail-Open)."""

    injected_tools: list[InjectedTool] = Field(default_factory=list)
    total_tokens: int = Field(default=0, ge=0)
    degraded: bool = False
    latency_ms: float = Field(default=0.0, ge=0)


# ---------------------------------------------------------------------------
# Lazy mounting (T5.2)
# ---------------------------------------------------------------------------


class MountRequest(StrictModel):
    """First-call mount request for on-demand lazy loading."""

    tool_id: str = Field(min_length=1)
    version: str | None = Field(default=None, description="None resolves the latest eligible version.")
    user_id: str = Field(min_length=1)
    task_id: str | None = None
    role: UserRole = UserRole.MEMBER
    timeout_sec: float | None = Field(default=None, gt=0)


class MountHandle(StrictModel):
    """Executable handle returned by :meth:`ILazyMounter.mount_and_prepare`."""

    mount_status: MountStatus
    tool_id: str = Field(min_length=1)
    version: str | None = None
    fallback_hint: str | None = Field(
        default=None,
        description="Structured fallback guidance when FAILED; guides the agent to write code itself.",
    )
    mount_ref: dict[str, Any] | None = Field(
        default=None,
        description="Native/CLI: isolated exec dir + entrypoint; MCP: pooled connection reference.",
    )
    lease_expires_at: datetime | None = Field(
        default=None, description="MCP idle-recycling deadline (15 min per contract)."
    )


# ---------------------------------------------------------------------------
# Governance (T6.x)
# ---------------------------------------------------------------------------


class HealthReport(BaseModel):
    """Snapshot of the global dependency health probe (T6.5)."""

    model_config = ConfigDict(extra="forbid")

    services: dict[str, ServiceHealth] = Field(default_factory=dict)
    degraded: bool = False
    failures: list[str] = Field(default_factory=list)
    checked_at: datetime


class AuditActor(StrictModel):
    """Actor block of an audit record."""

    user_id: str = Field(min_length=1)
    role: UserRole
    task_id: str | None = None
    session_id: str | None = Field(
        default=None, description="DSH session that produced the record, when known."
    )


class AuditTarget(StrictModel):
    """Target block of an audit record."""

    tool_id: str | None = None
    version: str | None = None
    namespace: str | None = None


class AuditRecord(StrictModel):
    """Append-only tamper-evident audit entry with forward hash chain (T6.2).

    ``record_hash`` must equal ``SHA-256(prev_record_hash + canonical_json(record))``
    computed by the audit writer; models here only validate the shape.
    """

    audit_id: str = Field(pattern=r"^aud_.+")
    prev_record_hash: str
    record_hash: str
    timestamp: datetime
    event_type: str = Field(min_length=1)
    actor: AuditActor
    target: AuditTarget
    sanitized_detail: dict[str, Any] = Field(
        default_factory=dict,
        description="Sanitized params digest and outcome; zero plaintext secrets allowed.",
    )

    @field_validator("prev_record_hash", "record_hash")
    @classmethod
    def _sha256_hex(cls, value: str) -> str:
        if not _SHA256_RE.match(value):
            raise ValueError(f"hash must be 64 lowercase hex characters, got {value!r}")
        return value

    @model_validator(mode="after")
    def _genesis_chain(self) -> "AuditRecord":
        if self.prev_record_hash != GENESIS_HASH and not _SHA256_RE.match(self.prev_record_hash):
            raise ValueError("prev_record_hash must be the genesis hash or a 64-hex digest")
        return self


class ReviewEvent(BaseModel):
    """Human-review event pushed by the unified notifier (T6.6)."""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(pattern=r"^rev_.+")
    event_type: ReviewEventType
    tool_id: str | None = None
    namespace: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    status: str = Field(default="open", description="open | confirmed | rejected | converged.")
    created_at: datetime
    resolved_at: datetime | None = None


class ReviewAction(str, Enum):
    """The reviewer decisions accepted by the workbench callback (T6.6)."""

    ADD_LABELS = "ADD_LABELS"
    CONFIRM_MERGE = "CONFIRM_MERGE"
    REJECT_MERGE = "REJECT_MERGE"
    APPROVE_REVERT = "APPROVE_REVERT"
    DENY_REVERT = "DENY_REVERT"


class ReviewCallbackResult(StrictModel):
    """Outcome of one RBAC-checked review action."""

    applied: bool
    event_id: str
    new_status: str
    reason: str | None = Field(
        default=None, description="Why the action was refused (denied/unknown/stale)."
    )


class InvocationRecord(StrictModel):
    """One tool invocation feeding ROI statistics (T6.2)."""

    tool_id: str = Field(pattern=r"^ast_.+")
    version: str | None = Field(
        default=None, description="Asset version executed, when known."
    )
    namespace: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    session_id: str | None = Field(
        default=None, description="DSH session that produced the invocation, when known."
    )
    success: bool
    tokens_saved: int = Field(
        default=0, ge=0, description="Token estimate saved by reusing this asset."
    )
    timestamp: datetime


class ToolROI(StrictModel):
    """ROI aggregation for one tool_id (T6.2)."""

    tool_id: str
    reuse_count: int = Field(default=0, ge=0)
    success_rate: float | None = Field(
        default=None, ge=0.0, le=1.0, description="None when no invocations observed."
    )
    estimated_tokens_saved: int = Field(default=0, ge=0)


class NamespaceROI(StrictModel):
    """ROI aggregation for one namespace (T6.2)."""

    namespace: str
    tool_count: int = Field(default=0, ge=0)
    reuse_count: int = Field(default=0, ge=0)
    success_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    estimated_tokens_saved: int = Field(default=0, ge=0)


class ROIReport(StrictModel):
    """Windowed ROI report over tools and namespaces (T6.2)."""

    window_start: datetime
    window_end: datetime
    tools: list[ToolROI] = Field(default_factory=list)
    namespaces: list[NamespaceROI] = Field(default_factory=list)
