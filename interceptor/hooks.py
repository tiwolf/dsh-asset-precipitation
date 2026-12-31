"""T1.1 lifecycle hook adapter: the only surface the harness calls.

:meth:`TraceInterceptor.on_tool_executed` runs inline on the hot path and is
Fail-Open: any internal error (filter crash, queue failure, malformed trace)
is captured into the local alert ring and the main task proceeds unaffected.
The hot-path budget is P99 < 10 ms; the hook only filters, builds one event,
and appends to the ring buffer.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Callable

from pydantic import BaseModel, Field

from core.interfaces import ITraceInterceptor, utcnow
from core.models import EnqueueResult, PrecipitationEvent, ToolExecutionTrace
from interceptor.filter import FilterConfig, TriggerFilter
from interceptor.queue import WALRingQueue


class InterceptorConfig(BaseModel):
    """Deployment-tunable knobs of the capture path."""

    enabled: bool = True
    capacity: int = Field(default=10_000, ge=1)
    wal_path: str | None = None
    filter_config: FilterConfig = Field(default_factory=FilterConfig)


class TraceInterceptor(ITraceInterceptor):
    """Concrete :class:`ITraceInterceptor` composing filter + WAL ring queue."""

    def __init__(
        self,
        config: InterceptorConfig | None = None,
        queue: WALRingQueue | None = None,
        trigger_filter: TriggerFilter | None = None,
    ) -> None:
        self._config = config or InterceptorConfig()
        self._queue = queue or WALRingQueue(
            capacity=self._config.capacity, wal_path=self._config.wal_path
        )
        self._filter = trigger_filter or TriggerFilter(self._config.filter_config)
        self._enabled = self._config.enabled
        self._alerts: deque[dict] = deque(maxlen=100)
        self._rejections: deque[dict] = deque(maxlen=100)
        self.alert_count = 0
        self.rejection_count = 0
        self._state_lock = threading.Lock()

    # -- hot-plug toggle ----------------------------------------------------

    @property
    def enabled(self) -> bool:
        with self._state_lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Flip the capture switch at runtime; disabled hooks become no-ops."""
        with self._state_lock:
            self._enabled = enabled

    # -- ITraceInterceptor ----------------------------------------------------

    def on_tool_executed(self, trace: ToolExecutionTrace) -> None:
        """Inline hook; never raises into the harness (Fail-Open).

        :param trace: observed execution record.
        """
        if not self.enabled:
            return
        try:
            decision = self._filter.evaluate(trace)
            if decision.accepted and decision.event is not None:
                result = self._queue.enqueue(decision.event)
                if not result.accepted:
                    self._record_alert(
                        f"queue rejected event {decision.event.event_id}: {result.reason}"
                    )
            else:
                self._record_rejection(trace, decision.reason.value if decision.reason else "UNKNOWN")
        except Exception as exc:
            self._record_alert(f"{type(exc).__name__}: {exc}")

    def enqueue(self, event: PrecipitationEvent) -> EnqueueResult:
        """Delegate to the ring queue; never raises (Fail-Open).

        :param event: event produced by the trigger filter.
        :returns: acceptance result, or a structured rejection on internal error.
        """
        try:
            return self._queue.enqueue(event)
        except Exception as exc:
            self._record_alert(f"enqueue: {type(exc).__name__}: {exc}")
            return EnqueueResult(accepted=False, reason="ERR_INTERCEPTOR_INTERNAL")

    def drain_for_processing(self, max_events: int) -> list[PrecipitationEvent]:
        """Pop up to ``max_events`` oldest events for the async consumer."""
        return self._queue.drain_for_processing(max_events)

    # -- observability ---------------------------------------------------------

    @property
    def queue(self) -> WALRingQueue:
        return self._queue

    @property
    def alerts(self) -> list[dict]:
        """Bounded local alert ring (Fail-Open diagnostics), newest last."""
        return list(self._alerts)

    @property
    def rejections(self) -> list[dict]:
        """Bounded structured reject log (T1.2 reason codes), newest last."""
        return list(self._rejections)

    def start_consumer(self, handler: Callable[[list[PrecipitationEvent]], None], **kwargs) -> None:
        self._queue.start_consumer(handler, **kwargs)

    def stop_consumer(self, timeout_s: float = 2.0) -> None:
        self._queue.stop_consumer(timeout_s)

    def close(self) -> None:
        self._queue.close()

    # -- internals -------------------------------------------------------------

    def _record_alert(self, message: str) -> None:
        self.alert_count += 1
        self._alerts.append({"timestamp": utcnow().isoformat(), "error": message})

    def _record_rejection(self, trace: ToolExecutionTrace, reason: str) -> None:
        self.rejection_count += 1
        self._rejections.append(
            {
                "timestamp": utcnow().isoformat(),
                "task_id": trace.task_id,
                "tool_name": trace.tool_name,
                "reason": reason,
            }
        )
