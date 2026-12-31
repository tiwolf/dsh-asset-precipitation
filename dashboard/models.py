"""Dashboard read models (T7.1): pydantic view payloads for the web UI.

Every model is a frozen response shape — the API serializes them with
``model_dump(mode="json")`` and the frontend renders them without
server-side HTML. Zero-value structures are always returned when no data
exists (the frontend must never error on an empty dashboard).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import field_validator

from core.models import SmokeTestResult, StrictModel


class StatusCount(StrictModel):
    """One lifecycle-status bucket of the cumulative asset count."""

    status: str
    count: int


class TrendPoint(StrictModel):
    """One time bucket of the dual trend line (new generations vs reuse)."""

    bucket: str
    new_generations: int
    reuse_events: int


class DistributionSlice(StrictModel):
    """One slice of a Domain/Protocol donut chart."""

    key: str
    count: int
    share: float


class KpiCards(StrictModel):
    """The four overview KPI cards (T7.2).

    :param reuse_rate: reuse-success calls / total tool calls; ``None``
        when no tool calls were observed (frontend renders an em dash).
    :param work_hours_saved: ``tokens_saved`` folded through the Q9
        baseline (tokens per freshly generated tool).
    """

    cumulative_assets: int
    status_distribution: list[StatusCount]
    reuse_rate: float | None
    reuse_success_calls: int
    total_tool_calls: int
    tokens_saved: int
    work_hours_saved: float
    dedup_intercepts: int
    dedup_by_level: dict[str, int]
    retrieval_hits: int = 0
    capture_filtered: int = 0


class DashboardOverview(StrictModel):
    """Full first-screen payload: KPIs + dual trend + distributions.

    ``namespaces`` lists every namespace visible to the caller (computed from
    the unfiltered asset set) so the frontend namespace dropdown stays stable
    while a single namespace filter is applied.
    """

    namespace: str | None
    namespaces: list[str]
    window_start: datetime
    window_end: datetime
    granularity: str
    kpis: KpiCards
    trends: list[TrendPoint]
    domain_distribution: list[DistributionSlice]
    protocol_distribution: list[DistributionSlice]


class LeaderboardRow(StrictModel):
    """One Top-20 leaderboard row (also the quadrant-matrix point)."""

    tool_id: str
    name: str
    namespace: str
    version: str
    status: str
    reuse_count: int
    success_rate: float | None
    tokens_saved: int
    invoke_count: int


class LineageNode(StrictModel):
    """One SemVer version node of an asset lineage tree."""

    version: str
    status: str
    created_at: datetime | None
    summary: str | None
    required_env_vars: list[str]
    input_schema: dict
    output_schema: dict
    smoke_report: SmokeTestResult | None


class LineageEdge(StrictModel):
    """One parent→child edge of the lineage tree (``parent`` null = root)."""

    parent: str | None
    child: str


class AssetLineage(StrictModel):
    """Asset detail page payload: lineage tree + contracts + smoke report."""

    tool_id: str
    name: str
    namespace: str
    nodes: list[LineageNode]
    edges: list[LineageEdge]
    can_govern: bool


class ReviewRow(StrictModel):
    """One review-workbench todo row (T7.4).

    ``old_code``/``new_code`` are convenience extracts of the diff payload
    (detail keys ``old_code``/``new_code``) for the two-column diff view.
    """

    event_id: str
    event_type: str
    tool_id: str | None
    namespace: str | None
    detail: dict
    status: str
    created_at: datetime
    resolved_at: datetime | None
    old_code: str | None
    new_code: str | None
    can_review: bool


class AuditRow(StrictModel):
    """One audit-search result row (sanitized detail only — never plaintext)."""

    audit_id: str
    timestamp: datetime
    event_type: str
    actor_user_id: str
    task_id: str | None
    tool_id: str | None
    namespace: str | None
    sanitized_detail: dict


class ChainVerifyResult(StrictModel):
    """Hash-chain verification verdict (T7.4 verify button)."""

    intact: bool
    record_count: int
    divergent_index: int | None


class ApiError(StrictModel):
    """Structured error payload (coded, actionable; never a bare 500)."""

    error_code: str
    message: str


ActivityBadgeType = Literal[
    "REUSE_SUCCESS",
    "NEW_PRECIPITATED",
    "FALSE_TRIGGER_BLOCKED",
]


class ActivityStreamConfig(StrictModel):
    """Activity-stream tunables.

    :param default_limit: default page size (cursor pagination, 1..100).
    :param tokens_per_fresh_tool: fallback tokens-saved estimate for one
        reuse hit when the audit record carries no explicit estimate.
    """

    default_limit: int = 50
    tokens_per_fresh_tool: int = 2000

    @field_validator("default_limit")
    @classmethod
    def _validate_default_limit(cls, value: int) -> int:
        """Keep the page size within the API's 1..100 range."""
        if value < 1 or value > 100:
            raise ValueError("default_limit must be between 1 and 100")
        return value

    @field_validator("tokens_per_fresh_tool")
    @classmethod
    def _validate_tokens_per_fresh_tool(cls, value: int) -> int:
        """Require a positive token baseline."""
        if value < 1:
            raise ValueError("tokens_per_fresh_tool must be positive")
        return value


class ActivityTriggerSource(StrictModel):
    """Who and where triggered one activity record."""

    task_id: str | None
    actor_name: str | None
    namespace: str | None


class ActivityStreamItem(StrictModel):
    """One business-semantic record rendered in the activity stream list.

    Only safe, pre-shaped fields are exposed — never raw code, inputs,
    outputs, query text, or unsanitized audit detail.
    """

    audit_id: str
    occurred_at: datetime
    badge_type: ActivityBadgeType
    sub_type_label: str
    tool_id: str | None
    tool_name: str | None
    tool_version: str | None
    trigger_source: ActivityTriggerSource
    saved_tokens_est: int
    reason_message: str | None


class ActivityStreamPage(StrictModel):
    """Cursor-paginated activity stream payload.

    ``items`` is ordered newest first. ``latest_cursor`` is the cursor to
    poll forward with; ``next_older_cursor`` fetches the next older page
    and is ``None`` when no older records exist.
    """

    items: list[ActivityStreamItem]
    next_older_cursor: str | None
    latest_cursor: str | None
