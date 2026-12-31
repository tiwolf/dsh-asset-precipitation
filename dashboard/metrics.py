"""T7.1 metrics pre-aggregation engine.

Pure aggregation over injected data (asset list, audit record dicts,
invocation records, review events) — no storage, no RBAC, no caching. The
:class:`dashboard.api.DashboardApi` layer owns permission filtering and the
TTL cache, so this module stays deterministic and trivially testable.

Metric definitions (TASKS_v2.1.md T7.1 / Q7 / Q9):

- ``reuse_rate`` = successful reuse calls (successful :class:`InvocationRecord`
  rows in the window) / total observed tool calls (all invocation rows in the
  window) — both numerator and denominator come from the same ROI plane.
  When the scope has no invocation rows at all (the live DSH integration only
  writes reuse audit events), reuse KPIs fall back to the audit reuse-success
  records that the activity stream renders (retrieval/mount reuse hits and
  ``ACTION_REUSE_INC`` dedup decisions), so stream and statistics agree.
- ``tokens_saved`` = summed ``tokens_saved`` over invocation rows (or the same
  per-event saved-token estimate as the activity stream in the fallback);
  ``work_hours_saved`` folds it through ``tokens_per_fresh_tool`` (Q9
  baseline: average code+retry tokens of one on-site generation).
- ``dedup_intercepts`` = ``DEDUP_DECISION`` records whose action is not
  ``ACTION_CREATE_NEW`` (any of the three funnel levels intercepted).
- ``retrieval_hits`` = ``TOOL_REUSED`` audit records emitted when search
  surfaces an asset (candidate exposure, not an invocation).
- ``capture_filtered`` = ``TOOL_CAPTURE_REJECTED`` audit records emitted by
  the capture filter (insufficient invocations, failed executions, etc.).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from core.interfaces import utcnow
from core.models import (
    InvocationRecord,
    ReviewEvent,
    ToolAsset,
    ToolStatus,
)
from governance.audit import AuditChain, ROIReporter
from governance.lifecycle import parse_semver

from .activity_stream import reuse_success_tokens
from .models import (
    AssetLineage,
    AuditRow,
    ChainVerifyResult,
    DashboardOverview,
    DistributionSlice,
    KpiCards,
    LeaderboardRow,
    LineageEdge,
    LineageNode,
    ReviewRow,
    StatusCount,
    TrendPoint,
)

_NEW_GENERATION_EVENTS = frozenset({"TOOL_ASSET_CREATED", "TOOL_PRECIPITATED"})
_REUSE_ACTION = "ACTION_REUSE_INC"
_CREATE_NEW_ACTION = "ACTION_CREATE_NEW"
_CAPTURED_EVENT = "TOOL_CAPTURED"
_DEDUP_EVENT = "DEDUP_DECISION"


@dataclass
class DashboardConfig:
    """Deployment-varying dashboard tunables (all settable from config).

    :param cache_ttl_sec: TTL of the API-level hot-aggregation cache.
    :param tokens_per_fresh_tool: Q9 baseline — average tokens (code plus
        retry interaction) of one on-site tool generation; the divisor that
        folds saved tokens into work hours.
    :param leaderboard_limit: default Top-N rows of the leaderboard.
    :param hourly_window_days: windows at most this wide bucket hourly.
    :param audit_search_limit: default page size of the audit search.
    :param activity_stream_limit: default page size of the activity stream.
    """

    cache_ttl_sec: float = 5.0
    tokens_per_fresh_tool: int = 2000
    leaderboard_limit: int = 20
    hourly_window_days: int = 7
    audit_search_limit: int = 100
    activity_stream_limit: int = 50

    def __post_init__(self) -> None:
        if self.cache_ttl_sec <= 0:
            raise ValueError("cache_ttl_sec must be positive")
        if self.tokens_per_fresh_tool <= 0:
            raise ValueError("tokens_per_fresh_tool must be positive")
        if self.leaderboard_limit <= 0:
            raise ValueError("leaderboard_limit must be positive")
        if self.hourly_window_days <= 0:
            raise ValueError("hourly_window_days must be positive")
        if self.audit_search_limit <= 0:
            raise ValueError("audit_search_limit must be positive")
        if self.activity_stream_limit <= 0 or self.activity_stream_limit > 100:
            raise ValueError("activity_stream_limit must be between 1 and 100")


def _parse_ts(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp (aware UTC assumed); ``None`` on error."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=utcnow().tzinfo)
    return parsed


def _bucket_key(moment: datetime, granularity: str) -> str:
    """The bucket label of one timestamp at the given granularity."""
    if granularity == "hour":
        return moment.strftime("%Y-%m-%dT%H:00")
    return moment.strftime("%Y-%m-%d")


def _bucket_range(
    start: datetime, end: datetime, granularity: str
) -> list[str]:
    """Ordered bucket labels intersecting ``[start, end)`` at granularity.

    The cursor is aligned down to the bucket boundary so a window that starts
    mid-hour/mid-day still covers the trailing partial bucket that contains
    events before ``end``.
    """
    labels: list[str] = []
    if granularity == "hour":
        cursor = start.replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    else:
        cursor = start.replace(hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=1)
    while cursor < end:
        labels.append(_bucket_key(cursor, granularity))
        cursor += step
    return labels


class MetricsEngine:
    """Stateless aggregation engine (T7.1).

    :param config: dashboard tunables.
    :param now_fn: clock for window defaults (injectable for tests).
    """

    def __init__(
        self, config: DashboardConfig | None = None, now_fn: Callable[[], datetime] = utcnow
    ) -> None:
        """Create the engine.

        :param config: tunables (defaults when omitted).
        :param now_fn: current-time source.
        """
        self._config = config or DashboardConfig()
        self._now_fn = now_fn

    @property
    def config(self) -> DashboardConfig:
        """The effective dashboard configuration."""
        return self._config

    # -- window resolution ---------------------------------------------------

    def resolve_window(
        self,
        range_spec: str = "7d",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> tuple[datetime, datetime, str]:
        """Resolve a ``7d`` / ``30d`` / ``custom`` range to concrete bounds.

        :param range_spec: ``7d``, ``30d`` or ``custom`` (custom requires
            ``start``/``end``).
        :param start: custom window start (aware UTC).
        :param end: custom window end (exclusive).
        :returns: ``(start, end, granularity)`` — hourly buckets for windows
            up to ``hourly_window_days``, daily beyond.
        :raises ValueError: custom range without complete bounds, or an
            unknown range spec.
        """
        now = self._now_fn()
        if range_spec == "custom":
            if start is None or end is None:
                raise ValueError("custom range requires start and end")
            if end <= start:
                raise ValueError("custom range end must be after start")
        elif range_spec in ("7d", "30d"):
            days = int(range_spec[:-1])
            end = end or now
            start = start or end - timedelta(days=days)
        else:
            raise ValueError(f"unknown range spec: {range_spec}")
        granularity = (
            "hour"
            if (end - start) <= timedelta(days=self._config.hourly_window_days)
            else "day"
        )
        return start, end, granularity

    # -- overview -------------------------------------------------------------

    def overview(
        self,
        assets: list[ToolAsset],
        audit_records: list[dict],
        invocations: list[InvocationRecord],
        namespace: str | None = None,
        range_spec: str = "7d",
        start: datetime | None = None,
        end: datetime | None = None,
        session_id: str | None = None,
    ) -> DashboardOverview:
        """Aggregate the first-screen overview (KPIs + trends + donuts).

        :param assets: RBAC-filtered asset list of the requesting actor.
        :param audit_records: RBAC-filtered audit record dicts.
        :param invocations: RBAC-filtered invocation records.
        :param namespace: optional namespace filter (assets/records already
            scoped by the caller; this narrows further).
        :param range_spec: ``7d`` / ``30d`` / ``custom``.
        :param start: custom start.
        :param end: custom end.
        :param session_id: optional DSH session narrowing for event, trend,
            and invocation metrics; untagged legacy rows are excluded there.
            Asset inventory metrics (cumulative assets and asset
            distributions) always span all sessions.
        :returns: :class:`DashboardOverview` with zero-value structures when
            no data exists.
        """
        win_start, win_end, granularity = self.resolve_window(range_spec, start, end)
        session_assets = self._session_assets(assets, audit_records, session_id)
        scoped = self._scope(
            session_assets, audit_records, invocations, namespace, session_id
        )
        assets_s, records_s, invocations_s = scoped
        inventory_assets, _, _ = self._scope(assets, [], [], namespace, None)
        # Invocations are window-scoped like audit records (half-open [start, end)).
        invocations_s = [
            inv for inv in invocations_s if win_start <= inv.timestamp < win_end
        ]

        # The ROI invocation plane is authoritative whenever it has rows in the
        # window. With no invocation rows (live DSH traffic only writes reuse
        # audit events), fall back to the audit reuse-success classification
        # the activity stream renders, so both views describe the same events.
        audit_reuse: list[tuple[dict, int]] = []
        if not invocations_s:
            for record in records_s:
                if not self._in_window(record, win_start, win_end):
                    continue
                tokens = reuse_success_tokens(
                    record, self._config.tokens_per_fresh_tool
                )
                if tokens is not None:
                    audit_reuse.append((record, tokens))

        if invocations_s:
            total_calls = len(invocations_s)
            reuse_success = sum(1 for inv in invocations_s if inv.success)
            tokens_saved = sum(inv.tokens_saved for inv in invocations_s)
        elif audit_reuse:
            total_calls = len(audit_reuse)
            reuse_success = len(audit_reuse)
            tokens_saved = sum(tokens for _, tokens in audit_reuse)
        else:
            total_calls = 0
            reuse_success = 0
            tokens_saved = 0
        reuse_rate = (reuse_success / total_calls) if total_calls else None
        work_hours = round(tokens_saved / self._config.tokens_per_fresh_tool, 2)

        intercepts = 0
        retrieval_hits = 0
        capture_filtered = 0
        by_level: dict[str, int] = defaultdict(int)
        new_by_bucket: dict[str, int] = defaultdict(int)
        reuse_by_bucket: dict[str, int] = defaultdict(int)
        creation_event_tools: set[str | None] = set()
        for record in records_s:
            if not self._in_window(record, win_start, win_end):
                continue
            event_type = record.get("event_type")
            moment = _parse_ts(record.get("timestamp"))
            if event_type == _DEDUP_EVENT:
                action = (record.get("sanitized_detail") or {}).get("action")
                if action in (_REUSE_ACTION, "ACTION_UPGRADE_MINOR"):
                    intercepts += 1
                    level = (record.get("sanitized_detail") or {}).get("level")
                    by_level[str(level) if level is not None else "unknown"] += 1
            elif event_type in _NEW_GENERATION_EVENTS and moment is not None:
                new_by_bucket[_bucket_key(moment, granularity)] += 1
                creation_event_tools.add((record.get("target") or {}).get("tool_id"))
            elif event_type == "TOOL_REUSED":
                retrieval_hits += 1
            elif event_type == "TOOL_CAPTURE_REJECTED":
                capture_filtered += 1
        # Legacy or imported assets may predate creation audit events; their
        # authoritative created_at fills the gap without double-counting when
        # a matching creation event exists in the same window.
        for asset in assets_s:
            created_at = _parse_ts(asset.audit_meta.created_at)
            if (
                created_at is not None
                and win_start <= created_at < win_end
                and asset.tool_id not in creation_event_tools
            ):
                new_by_bucket[_bucket_key(created_at, granularity)] += 1
        for inv in invocations_s:
            if inv.success:
                reuse_by_bucket[_bucket_key(inv.timestamp, granularity)] += 1
        for record, _tokens in audit_reuse:
            moment = _parse_ts(record.get("timestamp"))
            if moment is not None:
                reuse_by_bucket[_bucket_key(moment, granularity)] += 1

        trends = [
            TrendPoint(
                bucket=label,
                new_generations=new_by_bucket.get(label, 0),
                reuse_events=reuse_by_bucket.get(label, 0),
            )
            for label in _bucket_range(win_start, win_end, granularity)
        ]

        status_counts = [
            StatusCount(status=status.value, count=0) for status in ToolStatus
        ]
        status_index = {item.status: item for item in status_counts}
        domain_counts: dict[str, int] = defaultdict(int)
        protocol_counts: dict[str, int] = defaultdict(int)
        for asset in inventory_assets:
            item = status_index.get(asset.status.value)
            if item is not None:
                item.count += 1
            domain_counts[asset.classification.domain] += 1
            protocol_counts[asset.classification.protocol.value] += 1

        total_assets = len(inventory_assets)
        namespaces = {asset.namespace for asset in assets}
        namespaces.update(
            str(target_namespace)
            for record in records_s
            if (target_namespace := (record.get("target") or {}).get("namespace"))
        )
        namespaces.update(inv.namespace for inv in invocations_s)
        return DashboardOverview(
            namespace=namespace,
            namespaces=sorted(namespaces),
            window_start=win_start,
            window_end=win_end,
            granularity=granularity,
            kpis=KpiCards(
                cumulative_assets=total_assets,
                status_distribution=status_counts,
                reuse_rate=reuse_rate,
                reuse_success_calls=reuse_success,
                total_tool_calls=total_calls,
                tokens_saved=tokens_saved,
                work_hours_saved=work_hours,
                dedup_intercepts=intercepts,
                dedup_by_level=dict(by_level),
                retrieval_hits=retrieval_hits,
                capture_filtered=capture_filtered,
            ),
            trends=trends,
            domain_distribution=_slices(domain_counts, total_assets),
            protocol_distribution=_slices(protocol_counts, total_assets),
        )

    # -- leaderboard -----------------------------------------------------------

    def leaderboard(
        self,
        assets: list[ToolAsset],
        invocations: list[InvocationRecord],
        namespace: str | None = None,
        range_spec: str = "7d",
        start: datetime | None = None,
        end: datetime | None = None,
        sort_by: str = "reuse_count",
        limit: int | None = None,
        order: str = "desc",
        session_id: str | None = None,
        audit_records: list[dict] | None = None,
    ) -> list[LeaderboardRow]:
        """Top-N rows sorted by reuse count, success rate or tokens saved.

        All three ranking columns come from the ROI invocation aggregate —
        the single source of truth for reuse behaviour. When the scope has no
        invocation rows, they fall back to the same audit reuse-success events
        the activity stream shows (no mixing: the fallback runs only when the
        invocation plane is empty, preventing double counting).

        :param assets: RBAC-filtered assets.
        :param invocations: RBAC-filtered invocation records.
        :param namespace: optional namespace narrowing.
        :param range_spec: window spec.
        :param start: custom start.
        :param end: custom end.
        :param sort_by: ``reuse_count`` | ``success_rate`` | ``tokens_saved``.
        :param limit: row cap (default ``config.leaderboard_limit``).
        :param order: ``desc`` (default) or ``asc``.
        :param session_id: optional DSH session narrowing for invocations.
        :param audit_records: RBAC-filtered audit records for the fallback
            when no invocation rows exist in the window.
        :returns: leaderboard rows (also usable as quadrant-matrix points).
        :raises ValueError: unknown ``sort_by``.
        """
        if sort_by not in ("reuse_count", "success_rate", "tokens_saved"):
            raise ValueError(f"unknown sort_by: {sort_by}")
        if order not in ("desc", "asc"):
            raise ValueError(f"unknown order: {order}")
        win_start, win_end, _ = self.resolve_window(range_spec, start, end)
        assets_s, records_s, invocations_s = self._scope(
            assets, list(audit_records or []), invocations, namespace, session_id
        )
        invocations_s = [
            inv for inv in invocations_s if win_start <= inv.timestamp < win_end
        ]

        asset_by_id = {asset.tool_id: asset for asset in assets_s}
        rows: list[LeaderboardRow] = []
        if invocations_s:
            roi = ROIReporter(invocations_s).report(win_start, win_end)
            roi_by_tool = {row.tool_id: row for row in roi.tools}
            for tool_id, roi_row in roi_by_tool.items():
                asset = asset_by_id.get(tool_id)
                rows.append(
                    LeaderboardRow(
                        tool_id=tool_id,
                        name=asset.name if asset else tool_id,
                        namespace=asset.namespace if asset else "",
                        version=asset.version if asset else "",
                        status=asset.status.value if asset else "",
                        reuse_count=roi_row.reuse_count,
                        success_rate=roi_row.success_rate,
                        tokens_saved=roi_row.estimated_tokens_saved,
                        invoke_count=asset.metrics.invoke_count if asset else 0,
                    )
                )
        else:
            audit_by_tool: dict[str, list[tuple[str, int]]] = defaultdict(list)
            for record in records_s:
                if not self._in_window(record, win_start, win_end):
                    continue
                tokens = reuse_success_tokens(
                    record, self._config.tokens_per_fresh_tool
                )
                if tokens is None:
                    continue
                target = record.get("target") or {}
                detail = record.get("sanitized_detail") or {}
                tool_id = target.get("tool_id") or detail.get("tool_id")
                if not tool_id:
                    continue
                audit_by_tool[str(tool_id)].append(
                    (str(target.get("namespace") or ""), tokens)
                )
            for tool_id, entries in sorted(audit_by_tool.items()):
                asset = asset_by_id.get(tool_id)
                rows.append(
                    LeaderboardRow(
                        tool_id=tool_id,
                        name=asset.name if asset else tool_id,
                        namespace=asset.namespace if asset else entries[0][0],
                        version=asset.version if asset else "",
                        status=asset.status.value if asset else "",
                        reuse_count=len(entries),
                        success_rate=1.0,
                        tokens_saved=sum(tokens for _, tokens in entries),
                        invoke_count=asset.metrics.invoke_count if asset else 0,
                    )
                )
        rows.sort(key=lambda row: getattr(row, sort_by), reverse=order == "desc")
        cap = limit or self._config.leaderboard_limit
        return rows[:cap]

    # -- lineage -----------------------------------------------------------------

    def lineage(
        self,
        assets: list[ToolAsset],
        tool_id: str,
        smoke_reports: dict[str, object] | None = None,
        can_govern: bool = False,
    ) -> AssetLineage | None:
        """SemVer lineage tree of one asset family.

        :param assets: RBAC-filtered assets (the family must be visible).
        :param tool_id: the requested asset id.
        :param smoke_reports: optional ``tool_id -> SmokeTestResult`` map for
            the latest sandbox smoke report per version node.
        :param can_govern: whether the requester may govern (buttons shown).
        :returns: :class:`AssetLineage` or ``None`` when the tool_id is
            unknown or not visible to the caller.
        """
        target = next((a for a in assets if a.tool_id == tool_id), None)
        if target is None:
            return None
        family = [
            a
            for a in assets
            if a.namespace == target.namespace and a.name == target.name
        ]
        family.sort(key=lambda a: (*parse_semver(a.version), a.version))
        smoke_map = smoke_reports or {}
        nodes = [
            LineageNode(
                version=asset.version,
                status=asset.status.value,
                created_at=asset.audit_meta.created_at,
                summary=asset.contract.summary,
                required_env_vars=list(asset.runtime.required_env_vars),
                input_schema=asset.contract.input_schema,
                output_schema=asset.contract.output_schema,
                smoke_report=(
                    smoke_map.get(f"{asset.tool_id}:{asset.version}")
                    or smoke_map.get(asset.tool_id)
                ),
            )
            for asset in family
        ]
        edges = [
            LineageEdge(parent=asset.parent_version, child=asset.version)
            for asset in family
        ]
        return AssetLineage(
            tool_id=target.tool_id,
            name=target.name,
            namespace=target.namespace,
            nodes=nodes,
            edges=edges,
            can_govern=can_govern,
        )

    # -- reviews -----------------------------------------------------------------

    def review_rows(
        self, events: list[ReviewEvent], can_review: bool = False
    ) -> list[ReviewRow]:
        """Map review events to workbench rows (diff payload extracted).

        :param events: RBAC-filtered review events.
        :param can_review: whether the requester may act on rows (buttons).
        :returns: rows sorted oldest-first (todo queue order).
        """
        rows: list[ReviewRow] = []
        for event in sorted(events, key=lambda e: e.created_at):
            detail = event.detail or {}
            old_code = detail.get("old_code") or detail.get("existing_code")
            new_code = detail.get("new_code") or detail.get("candidate_code")
            rows.append(
                ReviewRow(
                    event_id=event.event_id,
                    event_type=event.event_type.value,
                    tool_id=event.tool_id,
                    namespace=event.namespace,
                    detail=detail,
                    status=event.status,
                    created_at=event.created_at,
                    resolved_at=event.resolved_at,
                    old_code=old_code if isinstance(old_code, str) else None,
                    new_code=new_code if isinstance(new_code, str) else None,
                    can_review=can_review,
                )
            )
        return rows

    # -- audit search / chain verify -----------------------------------------------

    def audit_rows(
        self,
        records: list[dict],
        task_id: str | None = None,
        tool_id: str | None = None,
        user_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[AuditRow]:
        """Paginated audit search over sanitized records (T7.4 retriever).

        :param records: RBAC-filtered audit record dicts.
        :param task_id: filter by ``actor.task_id``.
        :param tool_id: filter by ``target.tool_id``.
        :param user_id: filter by ``actor.user_id``.
        :param limit: page size (default ``config.audit_search_limit``).
        :param offset: page offset.
        :returns: matching rows, newest first.
        """
        rows: list[AuditRow] = []
        for record in records:
            actor = record.get("actor") or {}
            target = record.get("target") or {}
            if task_id is not None and actor.get("task_id") != task_id:
                continue
            if tool_id is not None and target.get("tool_id") != tool_id:
                continue
            if user_id is not None and actor.get("user_id") != user_id:
                continue
            moment = _parse_ts(record.get("timestamp"))
            rows.append(
                AuditRow(
                    audit_id=str(record.get("audit_id", "")),
                    timestamp=moment or utcnow(),
                    event_type=str(record.get("event_type", "")),
                    actor_user_id=str(actor.get("user_id", "")),
                    task_id=actor.get("task_id"),
                    tool_id=target.get("tool_id"),
                    namespace=target.get("namespace"),
                    sanitized_detail=record.get("sanitized_detail") or {},
                )
            )
        rows.sort(key=lambda row: row.timestamp, reverse=True)
        cap = limit or self._config.audit_search_limit
        return rows[offset : offset + cap]

    def verify_chain(self, records: list[dict]) -> ChainVerifyResult:
        """Verify the tamper-evident hash chain (T7.4 button backend).

        :param records: record dicts in chain order.
        :returns: verdict with the first divergent index (``None`` intact).
        """
        divergent = AuditChain.verify_records(records)
        return ChainVerifyResult(
            intact=divergent is None,
            record_count=len(records),
            divergent_index=divergent,
        )

    # -- internals ---------------------------------------------------------------

    def _scope(
        self,
        assets: list[ToolAsset],
        audit_records: list[dict],
        invocations: list[InvocationRecord],
        namespace: str | None,
        session_id: str | None = None,
    ) -> tuple[list[ToolAsset], list[dict], list[InvocationRecord]]:
        """Apply optional session and namespace narrowing (permissions already done)."""
        if session_id is not None:
            audit_records = [
                record
                for record in audit_records
                if (record.get("actor") or {}).get("session_id") == session_id
            ]
            invocations = [
                inv for inv in invocations if inv.session_id == session_id
            ]
        if namespace is None:
            return assets, audit_records, invocations
        return (
            [a for a in assets if a.namespace == namespace],
            [
                r
                for r in audit_records
                if (r.get("target") or {}).get("namespace") == namespace
            ],
            [inv for inv in invocations if inv.namespace == namespace],
        )

    def _session_assets(
        self,
        assets: list[ToolAsset],
        audit_records: list[dict],
        session_id: str | None,
    ) -> list[ToolAsset]:
        """Assets created by one session, matched through its creation events."""
        if session_id is None:
            return assets
        versioned: set[tuple[str, str]] = set()
        bare: set[str] = set()
        for record in audit_records:
            actor = record.get("actor") or {}
            if actor.get("session_id") != session_id:
                continue
            if record.get("event_type") not in _NEW_GENERATION_EVENTS:
                continue
            target = record.get("target") or {}
            tool_id = target.get("tool_id")
            if not tool_id:
                continue
            detail = record.get("sanitized_detail") or {}
            version = detail.get("version") or target.get("version")
            if version is None:
                bare.add(tool_id)
            else:
                versioned.add((tool_id, str(version)))
        return [
            asset
            for asset in assets
            if asset.tool_id in bare
            or (asset.tool_id, asset.version) in versioned
        ]

    def _in_window(self, record: dict, start: datetime, end: datetime) -> bool:
        """Whether a record timestamp falls in ``[start, end)``."""
        moment = _parse_ts(record.get("timestamp"))
        return moment is not None and start <= moment < end


def _slices(counts: dict[str, int], total: int) -> list[DistributionSlice]:
    """Sorted donut slices with shares (zero total yields zero shares)."""
    return [
        DistributionSlice(
            key=key, count=count, share=(count / total) if total else 0.0
        )
        for key, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
