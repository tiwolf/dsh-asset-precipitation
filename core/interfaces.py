"""Capability-seam interfaces (ABCs) frozen from ARCHITECTURE_CONTRACTS.md.

Each interface pairs a **Service Definition** here with implementations owned
by the pipeline packages (``interceptor/``, ``sanitizer/``, ``dedup/``,
``registry/``, ``injector/``, ``governance/``). Signatures mirror the contract
payloads exactly; implementations must honor the Fail-Open / Fail-Close
annotations in their docstrings.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone

from .models import (
    DeduplicationDecision,
    EnqueueResult,
    HealthReport,
    MountHandle,
    MountRequest,
    PrecipitationEvent,
    PreflightRequest,
    PreflightResponse,
    ReviewEvent,
    SanitizeResult,
    SmokeTestResult,
    ToolAsset,
    ToolExecutionTrace,
    ToolMetrics,
    ToolStatus,
)


class ITraceInterceptor(ABC):
    """Session 1 hook surface: synchronous capture, asynchronous buffering.

    ``on_tool_executed`` runs inline on the hot path and MUST stay under the
    10 ms P99 budget and Fail-Open: any internal error is swallowed and the
    main task proceeds unaffected.
    """

    @abstractmethod
    def on_tool_executed(self, trace: ToolExecutionTrace) -> None:
        """Inline hook called after every tool execution (P99 < 10 ms, Fail-Open).

        :param trace: observed execution record. Never raises into the caller.
        """

    @abstractmethod
    def enqueue(self, event: PrecipitationEvent) -> EnqueueResult:
        """Submit a precipitation event for asynchronous ingestion.

        Backpressure contract: when the buffer is full, evict lowest-priority
        events first (LOW > DUPLICATE > HIGH). Never raises into the caller.

        :param event: event produced by the trigger filter.
        :returns: acceptance result including any evicted event ids.
        """

    @abstractmethod
    def drain_for_processing(self, max_events: int) -> list[PrecipitationEvent]:
        """Pop up to ``max_events`` oldest events for the async consumer.

        Used by tests and the background worker to drive the pipeline.
        """


class ISanitizationGate(ABC):
    """Fail-Close gate: nothing enters the registry without passing both steps."""

    @abstractmethod
    def normalize_and_sanitize(self, event: PrecipitationEvent) -> SanitizeResult:
        """Extract contract/runtime info and strip secrets (Fail-Close).

        Engine failure or timeout yields ``status=BLOCKED`` with
        ``error_code="ERR_GATE_UNAVAILABLE"`` and the event goes to the
        dead-letter queue; it MUST NOT be stored.

        :param event: raw captured event.
        :returns: sanitize verdict plus the normalized draft asset when PASS.
        """

    @abstractmethod
    def run_sandbox_smoke(self, asset: ToolAsset) -> SmokeTestResult:
        """Sandboxed smoke run against the asset's input schema (Session 2+).

        Timeout or non-environment errors keep the asset at ``Draft``;
        security-rule hits discard the asset and raise a security alert.
        """


class ISmokeReportStore(ABC):
    """Persistence of the latest sandbox smoke result per tool (T7.3 feed).

    Service Definition; implementations live in ``registry/``. The dashboard
    reads ``all_latest`` to fill the lineage page's smoke-report field; the
    sanitization gate writes ``record`` after every real smoke run.
    """

    @abstractmethod
    def record(self, tool_id: str, result: SmokeTestResult, version: str | None = None) -> None:
        """Store the smoke result for ``tool_id`` at ``version``.

        :param tool_id: asset identifier the result belongs to.
        :param result: the smoke verdict to persist.
        :param version: asset version the report belongs to; ``None`` keeps
            the legacy tool-wide slot.
        """

    @abstractmethod
    def get(self, tool_id: str, version: str | None = None) -> SmokeTestResult | None:
        """The latest stored result for ``tool_id`` (or a specific version)."""

    @abstractmethod
    def all_latest(self) -> dict[str, SmokeTestResult]:
        """Every stored ``tool_id -> latest result`` pair."""

    def all_versions(self) -> dict[str, SmokeTestResult]:
        """Version-scoped results keyed ``tool_id:version``; optional override."""
        return {}


class IDeduplicator(ABC):
    """Three-level dedup funnel: exact → structural → semantic (short-circuit)."""

    @abstractmethod
    def evaluate(self, asset: ToolAsset) -> DeduplicationDecision:
        """Route one candidate asset through the funnel.

        :param asset: normalized draft asset.
        :returns: the first decision produced by a funnel level; comparison
            failures must conservatively route ``ACTION_CREATE_NEW``.
        """


class IPreflightInjector(ABC):
    """Task-start retrieval + lightweight injection (total budget 2000 tokens)."""

    @abstractmethod
    def retrieve_and_inject(self, request: PreflightRequest) -> PreflightResponse:
        """Retrieve eligible assets and build the compact injection payload.

        Hard-deadline Fail-Open contract: total timeout 300 ms (500 ms fuse);
        vector-tier timeouts degrade to BM25-only; when every dependency is
        down return ``injected_tools=[]`` with ``degraded=True``.

        :param request: task intent plus user namespace scope.
        """


class ILazyMounter(ABC):
    """On-demand full-fidelity mounting of one selected tool (P95 < 1 s)."""

    @abstractmethod
    def mount_and_prepare(self, request: MountRequest) -> MountHandle:
        """Validate permissions/env, then materialize or activate the tool.

        Native/CLI: fetch snapshot into an isolated directory with declared
        env vars registered. MCP: two-phase schema pre-registration plus
        pooled connection activation with 15-minute idle recycling. On
        failure return ``mount_status="FAILED"`` with a structured
        ``fallback_hint``; never raise into the agent loop.
        """


class IAssetStore(ABC):
    """Metadata registry persistence (SQLite/PostgreSQL adapter pair).

    Fail-Open: storage unavailability degrades retrieval, never blocks the
    main task; ingestion-side failures surface as ``ERR_SYS_STORAGE_DOWN``.
    """

    @abstractmethod
    def upsert_asset(self, asset: ToolAsset) -> None:
        """Insert or update one asset (UNIQUE(namespace, name, version))."""

    @abstractmethod
    def get_asset(self, namespace: str, name: str, version: str) -> ToolAsset | None:
        """Fetch one exact asset version, or ``None`` when absent."""

    @abstractmethod
    def list_assets(
        self,
        namespace: str | None = None,
        status: ToolStatus | None = None,
    ) -> list[ToolAsset]:
        """List assets with optional namespace/status filters."""

    @abstractmethod
    def increment_metric(self, tool_id: str, field: str, amount: int = 1) -> ToolMetrics:
        """Atomically adjust one metric counter and return the updated metrics."""

    @abstractmethod
    def search_bm25(self, query: str, top_k: int, candidate_assets: list[ToolAsset] | None = None) -> list[ToolAsset]:
        """BM25 keyword retrieval (Session 4 baseline; degraded-mode tier)."""

    @abstractmethod
    def upsert_vector(self, tool_id: str, vector: list[float]) -> None:
        """Store or replace the embedding vector of an asset (Session 4+)."""

    @abstractmethod
    def search_vector(self, query_vector: list[float], top_k: int) -> list[tuple[str, float]]:
        """Dense retrieval returning ``(tool_id, score)`` pairs (Session 4+)."""


class ISnapshotStore(ABC):
    """Versioned artifact snapshot storage (local directory / S3-compatible)."""

    @abstractmethod
    def put_snapshot(self, tool_id: str, version: str, payload: bytes) -> str:
        """Persist snapshot bytes and return the ``artifact_uri``."""

    @abstractmethod
    def get_snapshot(self, artifact_uri: str) -> bytes:
        """Fetch snapshot bytes by URI; raise on unavailability."""


class IEmbeddingProvider(ABC):
    """Pluggable embedding backend (Session 7; local/TF-IDF fallback or remote API)."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Stable identifier recorded in ``ArtifactRef.embedding_model``."""

    @abstractmethod
    def embed(self, text: str) -> list[float]:
        """Embed one summary string into a dense vector."""


class ILlmJudge(ABC):
    """Semantic equivalence judge with hard 3 s / daily-token budgets (Session 6)."""

    @abstractmethod
    def judge_equivalence(self, candidate: ToolAsset, existing: ToolAsset) -> bool:
        """Return True when contracts are equivalent and compatible.

        Timeout, budget exhaustion, or unavailability MUST return False so the
        funnel conservatively routes ``ACTION_CREATE_NEW``.
        """


class IRBAC(ABC):
    """Role + namespace/visibility authorization checks (Session 4 baseline)."""

    @abstractmethod
    def can_view(self, user_id: str, asset: ToolAsset) -> bool:
        """True when the user may retrieve/mount this asset."""

    @abstractmethod
    def can_govern(self, user_id: str, asset: ToolAsset) -> bool:
        """True when the user may change status/version of this asset."""


class IHealthProbe(ABC):
    """Global dependency health probe with fast circuit switch (Session 4)."""

    @abstractmethod
    def probe(self) -> HealthReport:
        """Probe every backing dependency and return a health snapshot."""

    @abstractmethod
    def preflight_degraded(self) -> bool:
        """True when preflight injection must skip remote tiers and Fail-Open."""


class IAuditSink(ABC):
    """Append-only audit persistence with hash chain (Session 9 implementation)."""

    @abstractmethod
    def append(self, record: dict) -> None:
        """Append one audit record; sink must reject plaintext secrets loudly."""

    @abstractmethod
    def verify_chain(self, records: list[dict]) -> bool:
        """Recompute the SHA-256 hash chain and report integrity."""


class INotifier(ABC):
    """Human-review event delivery (Session 9; CLI todo list + IM webhook card)."""

    @abstractmethod
    def notify(self, event: ReviewEvent) -> None:
        """Deliver one review event through configured channels (Fail-Open)."""


def utcnow() -> datetime:
    """Shared clock helper for audit/trace timestamps (aware UTC)."""
    return datetime.now(timezone.utc)
