"""T6.6 async review workbench: unified notifier + RBAC-checked callbacks.

Four human-intervention event classes (ReviewEventType): new-tool labels
pending, merge-candidate confirmation, redaction-revert requests, breaker
alerts. The workbench aggregates them into a CLI todo queue and pushes them
through pluggable notifier adapters (IM webhook cards included); reviewer
callbacks are RBAC-gated (Maintainers only) and open events auto-converge
after ``converge_after_days`` (default 7).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol

from core.errors import PrecipitationError
from core.interfaces import INotifier, utcnow
from core.models import (
    AuditActor,
    AuditTarget,
    ReviewAction,
    ReviewCallbackResult,
    ReviewEvent,
    ReviewEventType,
    ToolAsset,
    UserRole,
    Visibility,
)


class ReviewStore(Protocol):
    """Minimal persistence surface the workbench needs."""

    def upsert_review_event(self, event: ReviewEvent) -> None: ...

    def get_review_event(self, event_id: str) -> ReviewEvent | None: ...

    def list_review_events(
        self, status: str | None = None, event_type: ReviewEventType | None = None
    ) -> list[ReviewEvent]: ...


class CLIQueueNotifier(INotifier):
    """Adapter: appends review events to an in-memory CLI todo queue."""

    def __init__(self) -> None:
        """Create an empty todo queue."""
        self.queue: list[ReviewEvent] = []

    def notify(self, event: ReviewEvent) -> None:
        """Push one event onto the CLI todo queue."""
        self.queue.append(event)


class WebhookCardAdapter(INotifier):
    """Adapter: renders review events as IM webhook cards.

    :param sender: callable receiving the rendered card dict (tests inject
        a recorder; production wires the IM webhook client).
    """

    def __init__(self, sender) -> None:
        """Create the adapter.

        :param sender: ``sender(card: dict) -> None`` invoked per event.
        """
        self._sender = sender
        self.cards: list[dict] = []

    def notify(self, event: ReviewEvent) -> None:
        """Render one event as a webhook card and send it."""
        card = {
            "card_type": "review_event",
            "event_id": event.event_id,
            "event_type": event.event_type.value,
            "tool_id": event.tool_id,
            "namespace": event.namespace,
            "title": _CARD_TITLES.get(event.event_type, event.event_type.value),
            "detail": event.detail,
            "status": event.status,
        }
        self.cards.append(card)
        self._sender(card)


class InMemoryReviewStore:
    """Concrete in-memory :class:`ReviewStore` (dashboard + tests).

    Thread-safe dict keyed by ``event_id``; list filters mirror the
    :class:`ReviewStore` protocol semantics.
    """

    def __init__(self) -> None:
        """Create an empty event table."""
        self._events: dict[str, ReviewEvent] = {}
        self._lock = threading.Lock()

    def upsert_review_event(self, event: ReviewEvent) -> None:
        """Insert or replace one event."""
        with self._lock:
            self._events[event.event_id] = event

    def get_review_event(self, event_id: str) -> ReviewEvent | None:
        """Fetch one event by id (``None`` when absent)."""
        return self._events.get(event_id)

    def list_review_events(
        self, status: str | None = None, event_type: ReviewEventType | None = None
    ) -> list[ReviewEvent]:
        """List events with optional status/type filters."""
        with self._lock:
            events = list(self._events.values())
        if status is not None:
            events = [e for e in events if e.status == status]
        if event_type is not None:
            events = [e for e in events if e.event_type == event_type]
        return events


_CARD_TITLES = {
    ReviewEventType.NEW_TOOL_LABELS_PENDING: "新工具待补业务标签",
    ReviewEventType.MERGE_CANDIDATE_CONFIRM: "高相似度候选合并确认",
    ReviewEventType.REDACT_REVERT_REQUEST: "误脱敏回退申请",
    ReviewEventType.BREAKER_ALERT: "工具熔断告警",
}


@dataclass
class WorkbenchConfig:
    """Tunable knobs of the review workbench."""

    converge_after_days: int = 7
    """Open events auto-converge after this many days."""

    def __post_init__(self) -> None:
        if self.converge_after_days <= 0:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"converge_after_days must be positive, got {self.converge_after_days}",
            )


class ReviewWorkbench:
    """Unified event aggregator + RBAC-gated reviewer callback (T6.6).

    :param store: review-event persistence.
    :param rbac: governance-plane access control (Maintainers only).
    :param config: convergence window and limits.
    :param notifiers: additional adapters notified on every new event.
    """

    def __init__(
        self,
        store: ReviewStore,
        rbac,
        config: WorkbenchConfig | None = None,
        notifiers: list[INotifier] | None = None,
        asset_store=None,
        audit_writer=None,
    ) -> None:
        """Create the workbench.

        :param store: review-event store.
        :param rbac: RBAC table used to gate reviewer callbacks.
        :param config: convergence configuration.
        :param notifiers: CLI queue / webhook adapters (CLI queue is added
            automatically when omitted).
        :param asset_store: optional asset registry receiving label updates
            and owner lookups for callbacks.
        :param audit_writer: optional audit writer recording applied decisions.
        """
        self._store = store
        self._rbac = rbac
        self._config = config or WorkbenchConfig()
        self._cli = CLIQueueNotifier()
        self._notifiers: list[INotifier] = [self._cli, *(notifiers or [])]
        self._asset_store = asset_store
        self._audit_writer = audit_writer
        self.notifier_errors: list[str] = []
        self._lock = threading.Lock()
        self._seq = 0

    @property
    def cli_queue(self) -> CLIQueueNotifier:
        """The CLI todo queue adapter (always present)."""
        return self._cli

    def publish(
        self,
        event_type: ReviewEventType,
        reviewer_id: str,
        tool_id: str | None = None,
        namespace: str | None = None,
        detail: dict | None = None,
    ) -> ReviewEvent:
        """Publish one review event to the queue and all notifier adapters.

        :param event_type: one of the four intervention classes.
        :param reviewer_id: requester routed to the review plane.
        :param tool_id: affected tool (optional).
        :param namespace: affected namespace (optional).
        :param detail: event payload.
        :returns: the persisted :class:`ReviewEvent` (status ``open``).
        """
        if not reviewer_id:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG", "reviewer_id must not be empty"
            )
        with self._lock:
            self._seq += 1
            event = ReviewEvent(
                event_id=f"rev_{self._seq:08d}",
                event_type=event_type,
                tool_id=tool_id,
                namespace=namespace,
                detail=detail or {},
                status="open",
                created_at=utcnow(),
            )
            self._store.upsert_review_event(event)
        for notifier in self._notifiers:
            try:
                notifier.notify(event)
            except Exception as exc:  # noqa: BLE001 — notifier failures are fail-open
                self.notifier_errors.append(
                    f"{type(notifier).__name__}: {type(exc).__name__}: {exc}"
                )
        return event

    def todo_queue(self) -> list[ReviewEvent]:
        """Current open events in publish order (CLI todo view)."""
        return [
            event
            for event in self._store.list_review_events(status="open")
        ]

    def apply_callback(
        self,
        actor_id: str,
        event_id: str,
        action: ReviewAction,
        payload: dict | None = None,
    ) -> ReviewCallbackResult:
        """Apply one RBAC-checked reviewer decision.

        :param actor_id: the reviewer (must be a registered Maintainer).
        :param event_id: target event.
        :param action: the decision.
        :param payload: action payload (e.g. ``{"labels": [...]}``).
        :returns: :class:`ReviewCallbackResult`; ``applied=False`` with a
            reason when denied, unknown, or already resolved.
        :raises PrecipitationError: ``ERR_RBX_DENIED`` equivalent via reason field
            (callbacks never throw at the caller — they report).
        """
        if not actor_id:
            return ReviewCallbackResult(
                applied=False,
                event_id=event_id,
                new_status="open",
                reason="actor_id must not be empty",
            )
        with self._lock:
            return self._apply_callback_locked(actor_id, event_id, action, payload or {})

    def _event_owner(self, event: ReviewEvent) -> str | None:
        """Resolve the owning user of an event's asset when available."""
        owner = event.detail.get("owner_id") if isinstance(event.detail, dict) else None
        if isinstance(owner, str) and owner:
            return owner
        if self._asset_store is not None and event.tool_id:
            for asset in self._asset_store.list_assets():
                if asset.tool_id == event.tool_id:
                    return asset.owner_id
        return None

    def _apply_callback_locked(
        self,
        actor_id: str,
        event_id: str,
        action: ReviewAction,
        payload: dict,
    ) -> ReviewCallbackResult:
        """Serialize read-decide-write so concurrent callbacks apply once."""
        user = self._rbac._user(actor_id)  # noqa: SLF001 — RBAC is same-package
        event = self._store.get_review_event(event_id)
        is_maintainer = user is not None and user.role is UserRole.MAINTAINER
        is_owner = event is not None and self._event_owner(event) == actor_id
        if user is None or not (is_maintainer or is_owner):
            return ReviewCallbackResult(
                applied=False,
                event_id=event_id,
                new_status=event.status if event else "open",
                reason="actor is not a registered Maintainer or owning Owner",
            )
        if event is None:
            return ReviewCallbackResult(
                applied=False, event_id=event_id, new_status="open", reason="unknown event"
            )
        if event.status != "open":
            return ReviewCallbackResult(
                applied=False,
                event_id=event_id,
                new_status=event.status,
                reason=f"event already {event.status}",
            )
        now = utcnow()
        if action is ReviewAction.ADD_LABELS:
            labels = payload.get("labels") or []
            detail = dict(event.detail)
            detail["labels"] = list(detail.get("labels", [])) + list(labels)
            updated = event.model_copy(
                update={"detail": detail, "status": "confirmed", "resolved_at": now}
            )
            self._store.upsert_review_event(updated)
            self._apply_asset_labels(event, labels)
            status = "confirmed"
        elif action is ReviewAction.CONFIRM_MERGE:
            updated = event.model_copy(
                update={"status": "confirmed", "resolved_at": now}
            )
            self._store.upsert_review_event(updated)
            status = "confirmed"
        elif action is ReviewAction.REJECT_MERGE:
            updated = event.model_copy(
                update={"status": "rejected", "resolved_at": now}
            )
            self._store.upsert_review_event(updated)
            status = "rejected"
        elif action is ReviewAction.APPROVE_REVERT:
            updated = event.model_copy(
                update={"status": "confirmed", "resolved_at": now}
            )
            self._store.upsert_review_event(updated)
            status = "confirmed"
        elif action is ReviewAction.DENY_REVERT:
            updated = event.model_copy(
                update={"status": "rejected", "resolved_at": now}
            )
            self._store.upsert_review_event(updated)
            status = "rejected"
        else:
            return ReviewCallbackResult(
                applied=False, event_id=event_id, new_status=event.status, reason="unknown action"
            )
        if self._audit_writer is not None:
            self._audit_writer.append(
                "REVIEW_CALLBACK_APPLIED",
                AuditActor(user_id=actor_id, role=user.role),
                AuditTarget(tool_id=event.tool_id, namespace=event.namespace),
                {
                    "event_id": event_id,
                    "action": action.value,
                    "new_status": status,
                },
            )
        return ReviewCallbackResult(
            applied=True, event_id=event_id, new_status=status
        )

    def _apply_asset_labels(self, event: ReviewEvent, labels: list) -> None:
        """Merge reviewer labels into the asset's classification tags."""
        if self._asset_store is None or not event.tool_id:
            return
        asset = next(
            (a for a in self._asset_store.list_assets() if a.tool_id == event.tool_id),
            None,
        )
        if asset is None:
            return
        merged_tags = list(dict.fromkeys([*asset.classification.tags, *labels]))
        updated_asset = asset.model_copy(
            update={
                "classification": asset.classification.model_copy(
                    update={"tags": merged_tags}
                )
            }
        )
        self._asset_store.upsert_asset(updated_asset)

    def converge_stale(
        self, now=None, asset_updater=None, tool_ids: list[str] | None = None
    ) -> list[str]:
        """Auto-converge open events older than the configured window.

        :param now: evaluation instant (default: now).
        :param asset_updater: optional ``(tool_id, asset) -> None`` hook
            invoked for ``NEW_TOOL_LABELS_PENDING`` events whose asset is
            still missing business labels (placeholder fill).
        :param tool_ids: optional allow-list of tool_ids to converge.
        :returns: event_ids converged.
        """
        cutoff = (now or utcnow()) - timedelta(days=self._config.converge_after_days)
        converged: list[str] = []
        for event in self._store.list_review_events(status="open"):
            if event.created_at >= cutoff:
                continue
            if tool_ids is not None and event.tool_id not in tool_ids:
                continue
            if event.event_type is ReviewEventType.NEW_TOOL_LABELS_PENDING:
                if asset_updater is not None and event.tool_id:
                    asset_updater(event.tool_id, None)
            updated = event.model_copy(
                update={"status": "converged", "resolved_at": cutoff}
            )
            self._store.upsert_review_event(updated)
            converged.append(event.event_id)
        return converged
