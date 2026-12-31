"""T7.1 dashboard query API: RBAC-filtered routes, TTL cache, CSV export.

Route table (all JSON unless noted):

- ``GET  /api/v1/dashboard/overview``            first-screen aggregates
- ``GET  /api/v1/dashboard/overview/export.csv`` CSV report (escaped cells)
- ``GET  /api/v1/dashboard/leaderboard``         Top-N rows + matrix points
- ``GET  /api/v1/dashboard/activity-stream``     cursor-paginated activity feed
- ``GET  /api/v1/dashboard/assets/{tool_id}/lineage``  SemVer lineage detail
- ``POST /api/v1/dashboard/assets/{tool_id}/status``   promote/quarantine
- ``GET  /api/v1/dashboard/reviews``             review todo rows
- ``POST /api/v1/dashboard/reviews/{event_id}/callback`` reviewer decision
- ``GET  /api/v1/dashboard/audit/search``        sanitized audit retriever
- ``GET  /api/v1/dashboard/audit/verify``        hash-chain integrity check

Permission model (T6.1/T7.1): every read is filtered by the acting user
**before** aggregation — a Member never sees statistics of namespaces they
are not registered in, unknown actors get nothing. Hot GET routes are cached
for ``config.cache_ttl_sec`` (default 60 s) keyed by actor + parameters.
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from core.interfaces import utcnow
from core.models import (
    InvocationRecord,
    ReviewAction,
    ReviewEvent,
    ReviewEventType,
    ToolAsset,
    ToolStatus,
    UserRole,
)
from governance.audit import AuditWriter
from governance.rbac import RoleBasedAccessControl
from governance.review_workbench import ReviewWorkbench

from .activity_stream import ActivityStreamBuilder
from .metrics import DashboardConfig, MetricsEngine
from .models import ActivityStreamConfig, ApiError, AssetLineage, DashboardOverview

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def escape_csv_cell(value: object) -> str:
    """Escape one CSV cell: formula-injection prefix + HTML entities.

    Spreadsheet formula injection (``=CMD|...``) is neutralized by prefixing
    a single quote; HTML entities are escaped so the same payload is inert
    if a consumer renders the CSV as HTML (defence in depth for the T7.2
    export requirement). The guard quote is prepended *after* HTML escaping
    so it stays a literal ``'``.
    """
    text = "" if value is None else str(value)
    escaped = html.escape(text, quote=True)
    if text[:1] in _FORMULA_PREFIXES:
        escaped = "'" + escaped
    return escaped


def render_csv(overview: DashboardOverview) -> str:
    """Render an overview payload as a CSV report (escaped cells).

    :param overview: the aggregated overview.
    :returns: CSV text with KPI, trend and distribution sections.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL)
    kpis = overview.kpis

    def row(*cells: object) -> None:
        """Write one escaped CSV row (formula-injection + HTML safe)."""
        writer.writerow([escape_csv_cell(c) for c in cells])

    row("section", "key", "value")
    row("kpi", "cumulative_assets", kpis.cumulative_assets)
    row("kpi", "reuse_rate", kpis.reuse_rate if kpis.reuse_rate is not None else "")
    row("kpi", "reuse_success_calls", kpis.reuse_success_calls)
    row("kpi", "total_tool_calls", kpis.total_tool_calls)
    row("kpi", "tokens_saved", kpis.tokens_saved)
    row("kpi", "work_hours_saved", kpis.work_hours_saved)
    row("kpi", "dedup_intercepts", kpis.dedup_intercepts)
    row("kpi", "retrieval_hits", kpis.retrieval_hits)
    row("kpi", "capture_filtered", kpis.capture_filtered)
    for item in kpis.status_distribution:
        row("status", item.status, item.count)
    for point in overview.trends:
        row("trend", point.bucket, f"{point.new_generations}/{point.reuse_events}")
    for slice_ in overview.domain_distribution:
        row("domain", slice_.key, slice_.count)
    for slice_ in overview.protocol_distribution:
        row("protocol", slice_.key, slice_.count)
    return buffer.getvalue()


class DashboardDataSource(Protocol):
    """Where the dashboard pulls its current data (adapter seam)."""

    def get_assets(self) -> list[ToolAsset]: ...

    def get_audit_records(self) -> list[dict]: ...

    def get_invocations(self) -> list[InvocationRecord]: ...

    def get_review_events(self) -> list[ReviewEvent]: ...

    def get_smoke_reports(self) -> dict[str, object]: ...


class StaticDataSource:
    """Fixed-list data source (tests, demos, snapshot dashboards)."""

    def __init__(
        self,
        assets: list[ToolAsset] | None = None,
        audit_records: list[dict] | None = None,
        invocations: list[InvocationRecord] | None = None,
        review_events: list[ReviewEvent] | None = None,
        smoke_reports: dict[str, object] | None = None,
    ) -> None:
        """Create the source from injected lists.

        :param assets: asset master-table rows.
        :param audit_records: audit record dicts (chain order).
        :param invocations: invocation records.
        :param review_events: review events.
        :param smoke_reports: optional smoke report map.
        """
        self._assets = list(assets or [])
        self._audit_records = list(audit_records or [])
        self._invocations = list(invocations or [])
        self._review_events = list(review_events or [])
        self._smoke_reports = dict(smoke_reports or {})

    def get_assets(self) -> list[ToolAsset]:
        """The asset list."""
        return self._assets

    def get_audit_records(self) -> list[dict]:
        """The audit records."""
        return self._audit_records

    def get_invocations(self) -> list[InvocationRecord]:
        """The invocation records."""
        return self._invocations

    def get_review_events(self) -> list[ReviewEvent]:
        """The review events."""
        return self._review_events

    def get_smoke_reports(self) -> dict[str, object]:
        """The smoke report map."""
        return self._smoke_reports


class LiveDataSource:
    """Live wiring over the running pipeline components.

    :param asset_store: registry store (``list_assets``).
    :param audit_writer: T6.2 writer (``written_records``).
    :param roi_reporter: invocation history holder.
    :param review_store: T6.6 review event store.
    :param smoke_store: T7.3 latest-smoke-report store.
    """

    def __init__(
        self,
        asset_store,
        audit_writer: AuditWriter | None = None,
        roi_reporter=None,
        invocation_store=None,
        review_store=None,
        smoke_store=None,
        audit_sink=None,
    ) -> None:
        """Create the live source.

        :param asset_store: asset registry store.
        :param audit_writer: audit writer (optional).
        :param roi_reporter: ROI reporter holding invocations (optional).
        :param invocation_store: durable store exposing ``list_invocations()``.
        :param review_store: review event store (optional).
        :param smoke_store: smoke report store (optional).
        :param audit_sink: durable audit sink exposing ``all_records()``.
        """
        self._asset_store = asset_store
        self._audit_writer = audit_writer
        self._roi_reporter = roi_reporter
        self._invocation_store = invocation_store
        self._review_store = review_store
        self._smoke_store = smoke_store
        self._audit_sink = audit_sink

    def get_assets(self) -> list[ToolAsset]:
        """All assets from the registry store."""
        return self._asset_store.list_assets()

    def get_audit_records(self) -> list[dict]:
        """All records written so far (chain order)."""
        if self._audit_sink is not None:
            return list(self._audit_sink.all_records())
        return self._audit_writer.written_records() if self._audit_writer else []

    def get_invocations(self) -> list[InvocationRecord]:
        """Invocation history from the durable store, else the ROI reporter."""
        if self._invocation_store is not None:
            return list(self._invocation_store.list_invocations())
        if self._roi_reporter is None:
            return []
        return list(self._roi_reporter.invocations)

    def get_review_events(self) -> list[ReviewEvent]:
        """All review events."""
        if self._review_store is None:
            return []
        return self._review_store.list_review_events()

    def get_smoke_reports(self) -> dict[str, object]:
        """Smoke results per tool plus version-scoped entries (``{}`` when unset)."""
        if self._smoke_store is None:
            return {}
        merged: dict[str, object] = dict(self._smoke_store.all_latest())
        all_versions = getattr(self._smoke_store, "all_versions", None)
        if callable(all_versions):
            try:
                merged.update(all_versions())
            except Exception:
                pass
        return merged

    def upsert_asset(self, asset: ToolAsset) -> None:
        """Persist one asset through the underlying registry store."""
        self._asset_store.upsert_asset(asset)


@dataclass
class ApiResponse:
    """One HTTP response produced by :meth:`DashboardApi.handle`."""

    status: int
    content_type: str
    body: object
    """``dict``/list payloads are JSON; ``str`` bodies are written as-is."""


@dataclass
class _CacheEntry:
    value: ApiResponse
    expires_at: datetime


_JSON = "application/json; charset=utf-8"
_CSV = "text/csv; charset=utf-8"

_STATUS_ROUTES = re.compile(r"^/api/v1/dashboard/assets/([^/]+)/status$")
_LINEAGE_ROUTES = re.compile(r"^/api/v1/dashboard/assets/([^/]+)/lineage$")
_CALLBACK_ROUTES = re.compile(r"^/api/v1/dashboard/reviews/([^/]+)/callback$")

_ALLOWED_TRANSITIONS: dict[ToolStatus, frozenset[ToolStatus]] = {
    ToolStatus.RECOMMENDED: frozenset({ToolStatus.VERIFIED, ToolStatus.RECOMMENDED}),
    ToolStatus.QUARANTINED: frozenset(ToolStatus)
    - {ToolStatus.PENDING_ARTIFACT, ToolStatus.QUARANTINED},
    ToolStatus.DEPRECATED: frozenset(ToolStatus) - {ToolStatus.PENDING_ARTIFACT},
}


class DashboardApi:
    """RESTful dashboard facade (T7.1) over engine + data source + RBAC.

    :param source: data source adapter.
    :param rbac: access-control table (filtering + governance checks).
    :param engine: aggregation engine (default config).
    :param workbench: review workbench for callbacks (optional).
    :param audit_writer: audit writer for UI-triggered actions (optional;
        every merge/reject/quarantine action is audited when present).
    :param config: dashboard tunables (cache TTL etc.).
    :param now_fn: clock (injectable for cache/TTL tests).
    """

    def __init__(
        self,
        source: DashboardDataSource,
        rbac: RoleBasedAccessControl,
        engine: MetricsEngine | None = None,
        workbench: ReviewWorkbench | None = None,
        audit_writer: AuditWriter | None = None,
        config: DashboardConfig | None = None,
        now_fn: Callable[[], datetime] = utcnow,
    ) -> None:
        """Create the API facade.

        :param source: data source adapter.
        :param rbac: RBAC table.
        :param engine: aggregation engine.
        :param workbench: review workbench (callbacks).
        :param audit_writer: audit writer (action logging).
        :param config: dashboard tunables.
        :param now_fn: clock source.
        """
        self._source = source
        self._rbac = rbac
        self._engine = engine or MetricsEngine(config, now_fn)
        self._workbench = workbench
        self._audit_writer = audit_writer
        self._config = self._engine.config
        self._now_fn = now_fn
        self._cache: dict[str, _CacheEntry] = {}
        self._lock = threading.Lock()

    # -- public surface ---------------------------------------------------------

    def invalidate(self) -> None:
        """Drop every cached response (called after mutations)."""
        with self._lock:
            self._cache.clear()

    def handle(
        self,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> ApiResponse:
        """Route one request.

        :param method: HTTP method (GET/POST).
        :param path: request path (``/api/v1/dashboard/...``).
        :param query: parsed query-string parameters.
        :param body: parsed JSON body (POST routes).
        :returns: :class:`ApiResponse` (status, content type, payload).
        """
        query = query or {}
        actor = (body or {}).get("actor") or query.get("actor") or ""
        if not actor:
            return self._error(401, "ERR_DASHBOARD_NO_ACTOR", "actor is required")
        role = self._rbac.role_of(actor)
        if role is None:
            return self._error(403, "ERR_RBX_USER_UNKNOWN", "unknown actor")

        try:
            if method == "GET":
                return self._route_get(path, query, actor, role)
            if method == "POST":
                return self._route_post(path, body or {}, actor, role)
        except ValueError as exc:
            return self._error(400, "ERR_CALLER_INPUT_INVALID_ARG", str(exc))
        return self._error(404, "ERR_DASHBOARD_ROUTE_NOT_FOUND", f"no route: {path}")

    # -- GET routes ----------------------------------------------------------------

    def _route_get(
        self, path: str, query: dict[str, str], actor: str, role: UserRole
    ) -> ApiResponse:
        if path == "/api/v1/dashboard/overview":
            return self._cached(
                "overview",
                query,
                lambda: self._overview_response(query, actor, role),
                actor=actor,
                role=role,
            )
        if path == "/api/v1/dashboard/overview/export.csv":
            overview = self._overview_object(query, actor, role)
            return ApiResponse(200, _CSV, render_csv(overview))
        if path == "/api/v1/dashboard/leaderboard":
            return self._cached(
                "leaderboard",
                query,
                lambda: self._leaderboard_response(query, actor, role),
                actor=actor,
                role=role,
            )
        if path == "/api/v1/dashboard/activity-stream":
            return self._activity_stream_response(query, actor, role)
        lineage_match = _LINEAGE_ROUTES.match(path)
        if lineage_match:
            return self._lineage_response(lineage_match.group(1), actor, role)
        if path == "/api/v1/dashboard/reviews":
            return self._reviews_response(query, actor, role)
        if path == "/api/v1/dashboard/audit/search":
            return self._audit_search_response(query, actor, role)
        if path == "/api/v1/dashboard/audit/verify":
            return self._audit_verify_response(actor, role)
        return self._error(404, "ERR_DASHBOARD_ROUTE_NOT_FOUND", f"no route: {path}")

    # -- POST routes ---------------------------------------------------------------

    def _route_post(
        self, path: str, body: dict, actor: str, role: UserRole
    ) -> ApiResponse:
        callback_match = _CALLBACK_ROUTES.match(path)
        if callback_match:
            return self._review_callback_response(
                callback_match.group(1), body, actor, role
            )
        status_match = _STATUS_ROUTES.match(path)
        if status_match:
            return self._asset_status_response(
                status_match.group(1), body, actor, role
            )
        return self._error(404, "ERR_DASHBOARD_ROUTE_NOT_FOUND", f"no route: {path}")

    # -- route implementations ------------------------------------------------------

    def _visible_assets(self, actor: str, role: UserRole) -> list[ToolAsset]:
        """Assets the actor may see (Maintainer: all; Member: can_view)."""
        assets = self._source.get_assets()
        if role is UserRole.MAINTAINER:
            return assets
        return [a for a in assets if self._rbac.can_view(actor, a)]

    def _visible_records(
        self, actor: str, role: UserRole, *, strict_scope: bool = False
    ) -> list[dict]:
        """Audit records the actor may see (namespace/tool/own-actor scoped).

        :param actor: authenticated user id.
        :param role: authenticated user's dashboard role.
        :param strict_scope: when true, ignore the own-actor fallback so
            records stay strictly inside the actor's visible assets or
            namespaces.
        :returns: visible audit records in source order.
        """
        records = self._source.get_audit_records()
        if role is UserRole.MAINTAINER:
            return records
        visible_assets = self._visible_assets(actor, role)
        visible_tools = {a.tool_id for a in visible_assets}
        visible_pairs = {(a.tool_id, a.namespace) for a in visible_assets}
        namespaces = self._rbac.namespaces_of(actor)
        out: list[dict] = []
        for record in records:
            target = record.get("target") or {}
            actor_field = record.get("actor") or {}
            target_tool = target.get("tool_id")
            if target_tool:
                target_namespace = target.get("namespace")
                visible = (
                    (target_tool, target_namespace) in visible_pairs
                    if target_namespace
                    else target_tool in visible_tools
                )
            else:
                visible = target.get("namespace") in namespaces
            if visible or (
                not strict_scope and actor_field.get("user_id") == actor
            ):
                out.append(record)
        return out

    def _visible_activity_records(self, actor: str, role: UserRole) -> list[dict]:
        """Audit records visible to the activity stream (strict RBAC scope)."""
        return self._visible_records(actor, role, strict_scope=True)

    def _visible_reviews(self, actor: str, role: UserRole) -> list[ReviewEvent]:
        """Review events the actor may see."""
        events = self._source.get_review_events()
        if role is UserRole.MAINTAINER:
            return events
        visible_tools = {a.tool_id for a in self._visible_assets(actor, role)}
        namespaces = self._rbac.namespaces_of(actor)
        out: list[ReviewEvent] = []
        for event in events:
            if event.tool_id:
                if event.tool_id in visible_tools:
                    out.append(event)
            elif event.namespace in namespaces:
                out.append(event)
        return out

    def _window_kwargs(self, query: dict[str, str]) -> dict:
        """Parse range params into engine window kwargs."""
        kwargs: dict = {"range_spec": query.get("range", "7d")}
        if kwargs["range_spec"] == "custom":
            for key in ("start", "end"):
                raw = query.get(key)
                if raw:
                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    kwargs[key] = parsed
        return kwargs

    def _session_filter(self, query: dict[str, str]) -> str | None:
        """Validate the optional ``session_id`` narrowing parameter."""
        raw = query.get("session_id")
        if raw is None:
            return None
        value = raw.strip()
        if not value:
            raise ValueError("session_id must be a non-empty string")
        return value

    def _overview_object(
        self, query: dict[str, str], actor: str, role: UserRole
    ) -> DashboardOverview:
        """Aggregate the overview payload (pre-serialization)."""
        return self._engine.overview(
            assets=self._visible_assets(actor, role),
            audit_records=self._visible_records(actor, role),
            invocations=self._visible_invocations(actor, role),
            namespace=query.get("namespace"),
            session_id=self._session_filter(query),
            **self._window_kwargs(query),
        )

    def _overview_response(
        self, query: dict[str, str], actor: str, role: UserRole
    ) -> ApiResponse:
        overview = self._overview_object(query, actor, role)
        return ApiResponse(200, _JSON, overview.model_dump(mode="json"))

    def _visible_invocations(
        self, actor: str, role: UserRole
    ) -> list[InvocationRecord]:
        """Invocation records the actor may see (namespace-scoped)."""
        invocations = self._source.get_invocations()
        if role is UserRole.MAINTAINER:
            return invocations
        visible_pairs = {
            (a.tool_id, a.namespace) for a in self._visible_assets(actor, role)
        }
        return [
            inv for inv in invocations if (inv.tool_id, inv.namespace) in visible_pairs
        ]

    def _leaderboard_response(
        self, query: dict[str, str], actor: str, role: UserRole
    ) -> ApiResponse:
        limit = int(query.get("limit", self._config.leaderboard_limit))
        if limit <= 0 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        rows = self._engine.leaderboard(
            assets=self._visible_assets(actor, role),
            invocations=self._visible_invocations(actor, role),
            audit_records=self._visible_records(actor, role),
            namespace=query.get("namespace"),
            sort_by=query.get("sort", "reuse_count"),
            limit=limit,
            order=query.get("order", "desc"),
            session_id=self._session_filter(query),
            **self._window_kwargs(query),
        )
        return ApiResponse(
            200, _JSON, {"rows": [r.model_dump(mode="json") for r in rows]}
        )

    def _activity_stream_response(
        self, query: dict[str, str], actor: str, role: UserRole
    ) -> ApiResponse:
        """Cursor-paginated activity stream over RBAC-visible audit rows."""
        raw_limit = query.get("limit")
        if raw_limit in (None, ""):
            limit = self._config.activity_stream_limit
        else:
            try:
                limit = int(raw_limit)
            except ValueError:
                raise ValueError("limit must be an integer between 1 and 100") from None
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        namespace = query.get("namespace") or None
        cursor = query.get("cursor") or None
        direction = query.get("direction") or "older"
        filter_type = query.get("filter_type") or "ALL"
        lang = query.get("lang") or "zh"
        assets = self._visible_assets(actor, role)
        builder = ActivityStreamBuilder(
            assets,
            ActivityStreamConfig(
                default_limit=self._config.activity_stream_limit,
                tokens_per_fresh_tool=self._config.tokens_per_fresh_tool,
            ),
        )
        page = builder.build(
            self._visible_activity_records(actor, role),
            limit=limit,
            cursor=cursor,
            direction=direction,
            filter_type=filter_type,
            namespace=namespace,
            lang=lang,
            now=self._now_fn(),
            session_id=self._session_filter(query),
        )
        return ApiResponse(200, _JSON, page.model_dump(mode="json"))

    def _lineage_response(self, tool_id: str, actor: str, role: UserRole) -> ApiResponse:
        assets = self._visible_assets(actor, role)
        lineage = self._engine.lineage(
            assets=assets,
            tool_id=tool_id,
            smoke_reports=self._source.get_smoke_reports(),
            can_govern=self._rbac.can_govern(actor, _asset_or_none(assets, tool_id))
            if _asset_or_none(assets, tool_id) is not None
            else False,
        )
        if lineage is None:
            return self._error(
                404, "ERR_DASHBOARD_ASSET_NOT_FOUND", f"asset not visible: {tool_id}"
            )
        return ApiResponse(200, _JSON, lineage.model_dump(mode="json"))

    def _reviews_response(
        self, query: dict[str, str], actor: str, role: UserRole
    ) -> ApiResponse:
        can_review = role is UserRole.MAINTAINER
        events = self._visible_reviews(actor, role)
        status = query.get("status")
        if status:
            events = [e for e in events if e.status == status]
        event_type = query.get("type")
        if event_type:
            events = [e for e in events if e.event_type.value == event_type]
        rows = self._engine.review_rows(events, can_review=can_review)
        if not can_review:
            owners = {a.tool_id: a.owner_id for a in self._visible_assets(actor, role)}
            rows = [
                row.model_copy(
                    update={
                        "can_review": owners.get(row.tool_id or "") == actor
                        or (row.detail or {}).get("owner_id") == actor
                    }
                )
                for row in rows
            ]
        return ApiResponse(
            200, _JSON, {"rows": [r.model_dump(mode="json") for r in rows]}
        )

    def _audit_search_response(
        self, query: dict[str, str], actor: str, role: UserRole
    ) -> ApiResponse:
        limit = int(query.get("limit", self._config.audit_search_limit))
        offset = int(query.get("offset", 0))
        if limit <= 0 or limit > 500 or offset < 0:
            raise ValueError("limit must be 1..500 and offset must be non-negative")
        all_rows = self._engine.audit_rows(
            records=self._visible_records(actor, role),
            task_id=query.get("task_id"),
            tool_id=query.get("tool_id"),
            user_id=query.get("user_id"),
            limit=100000,
            offset=0,
        )
        total = len(all_rows)
        rows = all_rows[offset : offset + limit]
        return ApiResponse(200, _JSON, {
            "rows": [r.model_dump(mode="json") for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(rows) < total,
        })

    def _audit_verify_response(self, actor: str, role: UserRole) -> ApiResponse:
        if role is UserRole.MAINTAINER:
            result = self._engine.verify_chain(self._visible_records(actor, role))
            return ApiResponse(200, _JSON, result.model_dump(mode="json"))
        # Non-Maintainers get the overall verdict over the complete chain
        # without per-record counts or divergent positions.
        verdict = self._engine.verify_chain(self._source.get_audit_records())
        result = verdict.model_copy(update={"record_count": 0, "divergent_index": None})
        return ApiResponse(200, _JSON, result.model_dump(mode="json"))

    def _review_callback_response(
        self, event_id: str, body: dict, actor: str, role: UserRole
    ) -> ApiResponse:
        if self._workbench is None:
            return self._error(
                503, "ERR_DASHBOARD_NO_WORKBENCH", "review workbench not wired"
            )
        raw_action = body.get("action")
        try:
            action = ReviewAction(raw_action)
        except ValueError:
            return self._error(
                400, "ERR_CALLER_INPUT_INVALID_ARG", f"unknown action: {raw_action}"
            )
        result = self._workbench.apply_callback(
            actor_id=actor,
            event_id=event_id,
            action=action,
            payload=body.get("payload") or {},
        )
        if not result.applied:
            if result.reason and "already" in result.reason:
                # T7.4: concurrent approval conflict — the todo was taken.
                return self._error(
                    409,
                    "ERR_REVIEW_CONFLICT",
                    "该待办已被其他管理员处理",  # noqa: RUF002 — user-facing copy
                )
            return self._error(
                403, "ERR_RBX_DENIED", result.reason or "callback denied"
            )
        self._audit_action(
            actor,
            "REVIEW_CALLBACK_APPLIED",
            detail={"action": action.value, "event_id": event_id},
        )
        self.invalidate()
        return ApiResponse(
            200, _JSON, {"applied": True, "new_status": result.new_status}
        )

    def _asset_status_response(
        self, tool_id: str, body: dict, actor: str, role: UserRole
    ) -> ApiResponse:
        assets = self._visible_assets(actor, role)
        asset = _asset_or_none(assets, tool_id)
        if asset is None:
            return self._error(
                404, "ERR_DASHBOARD_ASSET_NOT_FOUND", f"asset not visible: {tool_id}"
            )
        if not self._rbac.can_govern(actor, asset):
            return self._error(
                403, "ERR_RBX_DENIED", "only Maintainers may change asset status"
            )
        try:
            target_status = ToolStatus(body.get("status"))
        except ValueError:
            return self._error(
                400,
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"unknown status: {body.get('status')}",
            )
        allowed = _ALLOWED_TRANSITIONS.get(target_status)
        if allowed is None or asset.status not in allowed:
            return self._error(
                409,
                "ERR_ASSET_STATUS_TRANSITION",
                f"cannot move {asset.status.value} -> {target_status.value}",
            )
        updated = asset.model_copy(update={"status": target_status})
        if hasattr(self._source, "upsert_asset"):
            self._source.upsert_asset(updated)  # type: ignore[attr-defined]
        self._audit_action(
            actor,
            "TOOL_STATUS_CHANGED",
            tool_id=tool_id,
            namespace=asset.namespace,
            detail={"from": asset.status.value, "to": target_status.value},
        )
        self.invalidate()
        return ApiResponse(
            200, _JSON, {"tool_id": tool_id, "status": target_status.value}
        )

    # -- helpers ---------------------------------------------------------------------

    def _audit_action(
        self,
        actor: str,
        event_type: str,
        tool_id: str | None = None,
        namespace: str | None = None,
        detail: dict | None = None,
    ) -> None:
        """Write one UI-triggered action into the tamper-evident audit chain."""
        if self._audit_writer is None:
            return
        from core.models import AuditActor, AuditTarget

        self._audit_writer.append(
            event_type,
            AuditActor(user_id=actor, role=self._rbac.role_of(actor) or UserRole.MEMBER),
            AuditTarget(tool_id=tool_id, namespace=namespace),
            detail or {},
        )

    def _cached(
        self,
        name: str,
        query: dict[str, str],
        compute: Callable[[], ApiResponse],
        actor: str = "",
        role: UserRole | None = None,
    ) -> ApiResponse:
        """TTL-cached GET route (keyed by name + actor + params)."""
        revision = getattr(self._rbac, "revision", 0)
        role_value = role.value if role is not None else ""
        key = json.dumps(
            [name, actor, role_value, revision, sorted(query.items())],
            ensure_ascii=False,
        )
        now = self._now_fn()
        with self._lock:
            entry = self._cache.get(key)
            if entry is not None and entry.expires_at > now:
                return entry.value
        response = compute()
        with self._lock:
            self._cache[key] = _CacheEntry(
                value=response,
                expires_at=now + timedelta(seconds=self._config.cache_ttl_sec),
            )
        return response

    def _error(self, status: int, code: str, message: str) -> ApiResponse:
        """Structured error response."""
        payload = ApiError(error_code=code, message=message)
        return ApiResponse(status, _JSON, payload.model_dump(mode="json"))


def _asset_or_none(assets: list[ToolAsset], tool_id: str) -> ToolAsset | None:
    """Find one asset by id (``None`` when absent)."""
    return next((a for a in assets if a.tool_id == tool_id), None)
