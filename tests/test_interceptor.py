"""Session 2 acceptance: T1.1 hook budget/Fail-Open, T1.2 filter criteria,
T1.3 backpressure eviction + WAL restart recovery (PHASE1_PROMPTS.md)."""

from __future__ import annotations

import threading
import time

import pytest

from core.interfaces import utcnow
from core.models import (
    EnqueueResult,
    EventContext,
    EventPriority,
    ExecutionStatus,
    PrecipitationEvent,
    Protocol,
    RawPayload,
    ToolExecutionTrace,
)
from interceptor import (
    FilterConfig,
    FilterRejectReason,
    InterceptorConfig,
    TraceInterceptor,
    TriggerFilter,
    WALRingQueue,
)

VALID_CODE = "def clean_csv(path: str, threshold: float = 3.0):\n    return path, threshold\n"


def make_trace(**overrides) -> ToolExecutionTrace:
    base = dict(
        task_id="task_1",
        user_id="u_1",
        tool_name="clean_csv",
        protocol=Protocol.NATIVE_PYTHON,
        code_or_config=VALID_CODE,
        execution_status=ExecutionStatus.SUCCESS,
        same_task_invoke_count=2,
    )
    base.update(overrides)
    return ToolExecutionTrace(**base)


def make_event(event_id: str, priority: EventPriority = EventPriority.LOW) -> PrecipitationEvent:
    return PrecipitationEvent(
        event_id=event_id,
        timestamp=utcnow(),
        priority=priority,
        context=EventContext(task_id="t", user_id="u"),
        raw_payload=RawPayload(
            protocol=Protocol.NATIVE_PYTHON,
            tool_name="t",
            code_or_config="x",
            execution_status=ExecutionStatus.SUCCESS,
        ),
    )


# ---------------------------------------------------------------------------
# T1.2 trigger filter
# ---------------------------------------------------------------------------


def test_filter_rejects_non_success():
    decision = TriggerFilter().evaluate(make_trace(execution_status=ExecutionStatus.FAILURE))
    assert not decision.accepted
    assert decision.reason is FilterRejectReason.FILTER_NOT_SUCCESS


def test_filter_rejects_first_invoke_without_registrable():
    decision = TriggerFilter().evaluate(
        make_trace(same_task_invoke_count=1, explicit_registrable=False)
    )
    assert decision.reason is FilterRejectReason.FILTER_INSUFFICIENT_INVOKE_COUNT


def test_filter_passes_registrable_first_invoke_as_high():
    decision = TriggerFilter().evaluate(
        make_trace(same_task_invoke_count=1, explicit_registrable=True)
    )
    assert decision.accepted and decision.event is not None
    assert decision.event.priority is EventPriority.HIGH


def test_filter_priority_low_duplicate_high():
    trigger = TriggerFilter()
    first = trigger.evaluate(make_trace(same_task_invoke_count=2))
    second = trigger.evaluate(make_trace(same_task_invoke_count=2))  # same signature
    third = trigger.evaluate(make_trace(same_task_invoke_count=3))
    assert first.event.priority is EventPriority.LOW
    assert second.event.priority is EventPriority.DUPLICATE
    assert third.event.priority is EventPriority.HIGH


def test_filter_parse_error_and_missing_contract():
    broken = TriggerFilter().evaluate(make_trace(code_or_config="def ("))
    assert broken.reason is FilterRejectReason.FILTER_PARSE_ERROR
    no_params = TriggerFilter().evaluate(make_trace(code_or_config="def f():\n    return 1\n"))
    assert no_params.reason is FilterRejectReason.FILTER_NO_CONTRACT


def test_filter_method_only_self_has_no_contract():
    code = "class Repo:\n    def save(self):\n        return 1\n"
    decision = TriggerFilter().evaluate(make_trace(code_or_config=code))
    assert decision.reason is FilterRejectReason.FILTER_NO_CONTRACT


def test_filter_mcp_requires_input_schema():
    missing = TriggerFilter().evaluate(
        make_trace(protocol=Protocol.MCP_TOOL, code_or_config='{"name": "x"}')
    )
    assert missing.reason is FilterRejectReason.FILTER_NO_CONTRACT
    ok = TriggerFilter().evaluate(
        make_trace(
            protocol=Protocol.MCP_TOOL,
            code_or_config='{"name": "x", "inputSchema": {"type": "object"}}',
        )
    )
    assert ok.accepted


def test_filter_http_wrapper_requires_url_and_method():
    ok = TriggerFilter().evaluate(
        make_trace(protocol=Protocol.HTTP_WRAPPER, code_or_config='{"url": "/api", "method": "GET"}')
    )
    assert ok.accepted
    missing = TriggerFilter().evaluate(
        make_trace(protocol=Protocol.HTTP_WRAPPER, code_or_config='{"url": "/api"}')
    )
    assert missing.reason is FilterRejectReason.FILTER_NO_CONTRACT


def test_filter_config_is_tunable():
    trigger = TriggerFilter(FilterConfig(min_invoke_count=5))
    decision = trigger.evaluate(make_trace(same_task_invoke_count=3))
    assert decision.reason is FilterRejectReason.FILTER_INSUFFICIENT_INVOKE_COUNT


# ---------------------------------------------------------------------------
# T1.3 ring buffer: eviction order, drain order, concurrency
# ---------------------------------------------------------------------------


def test_queue_evicts_low_before_duplicate_before_high():
    queue = WALRingQueue(capacity=3)
    for i in range(3):
        queue.enqueue(make_event(f"evt_low{i}", EventPriority.LOW))
    result = queue.enqueue(make_event("evt_dup0", EventPriority.DUPLICATE))
    assert result.evicted_event_ids == ["evt_low0"]
    result = queue.enqueue(make_event("evt_high0", EventPriority.HIGH))
    assert result.evicted_event_ids == ["evt_low1"]
    assert len(queue) == 3
    drained = {e.event_id for e in queue.drain_for_processing(10)}
    assert drained == {"evt_low2", "evt_dup0", "evt_high0"}
    assert queue.evicted_count == 2


def test_queue_drain_returns_insertion_order():
    queue = WALRingQueue(capacity=10)
    queue.enqueue(make_event("evt_a", EventPriority.HIGH))
    queue.enqueue(make_event("evt_b", EventPriority.LOW))
    queue.enqueue(make_event("evt_c", EventPriority.DUPLICATE))
    assert [e.event_id for e in queue.drain_for_processing(2)] == ["evt_a", "evt_b"]


def test_queue_burst_15k_under_backpressure_no_overflow():
    capacity = 500
    queue = WALRingQueue(capacity=capacity)
    errors: list[BaseException] = []

    def worker(thread_id: int) -> None:
        try:
            for i in range(1900):
                queue.enqueue(make_event(f"evt_t{thread_id}_{i}", EventPriority.LOW))
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert queue.enqueued_count == 8 * 1900
    assert len(queue) <= capacity
    assert queue.evicted_count == 8 * 1900 - capacity


# ---------------------------------------------------------------------------
# T1.3 WAL restart recovery
# ---------------------------------------------------------------------------


def test_wal_recovery_restores_unacked_events(tmp_path):
    wal = tmp_path / "events.wal"
    queue = WALRingQueue(capacity=100, wal_path=wal)
    for i in range(50):
        queue.enqueue(make_event(f"evt_{i:03d}"))
    acked_ids = [e.event_id for e in queue.drain_for_processing(20)]
    queue.close()

    revived = WALRingQueue(capacity=100, wal_path=wal)
    restored = revived.recover()
    assert restored == 30
    recovered = revived.drain_for_processing(50)
    assert [e.event_id for e in recovered] == [f"evt_{i:03d}" for i in range(20, 50)]
    assert not (set(acked_ids) & {e.event_id for e in recovered})
    revived.close()


def test_wal_recovery_enforces_capacity_with_eviction(tmp_path):
    wal = tmp_path / "events.wal"
    queue = WALRingQueue(capacity=10, wal_path=wal)
    for i in range(15):
        queue.enqueue(make_event(f"evt_{i:02d}"))
    queue.close()

    revived = WALRingQueue(capacity=10, wal_path=wal)
    revived.recover()
    assert len(revived) == 10
    revived.close()


def test_wal_corrupt_line_is_skipped_with_warning(tmp_path):
    wal = tmp_path / "events.wal"
    queue = WALRingQueue(capacity=10, wal_path=wal)
    queue.enqueue(make_event("evt_ok"))
    queue.close()
    with open(wal, "a", encoding="utf-8") as handle:
        handle.write("{corrupt json\n")

    revived = WALRingQueue(capacity=10, wal_path=wal)
    assert revived.recover() == 1
    assert any("corrupt" in err for err in revived.wal_errors)
    revived.close()


def test_background_consumer_delivers_async():
    queue = WALRingQueue(capacity=100)
    received: list[PrecipitationEvent] = []
    done = threading.Event()

    def handler(batch):
        received.extend(batch)
        if len(received) >= 10:
            done.set()

    for i in range(10):
        queue.enqueue(make_event(f"evt_{i:02d}"))
    queue.start_consumer(handler, batch_size=4, poll_interval_s=0.01)
    try:
        assert done.wait(timeout=5.0), "consumer did not deliver 10 events in time"
    finally:
        queue.stop_consumer()
    assert {e.event_id for e in received} == {f"evt_{i:02d}" for i in range(10)}


# ---------------------------------------------------------------------------
# T1.1 hook: P99 latency, Fail-Open, hot-plug toggle
# ---------------------------------------------------------------------------


def test_hook_inline_latency_p99_under_10ms():
    interceptor = TraceInterceptor(InterceptorConfig(capacity=10_000))
    durations: list[float] = []
    try:
        for i in range(2000):
            trace = make_trace(tool_name=f"tool_{i % 50}", code_or_config=VALID_CODE)
            start = time.perf_counter()
            interceptor.on_tool_executed(trace)
            durations.append(time.perf_counter() - start)
    finally:
        interceptor.close()
    durations.sort()
    p99 = durations[int(0.99 * len(durations))]
    assert p99 < 0.010, f"hook P99 {p99 * 1000:.2f} ms exceeds 10 ms budget"
    assert sum(durations) / len(durations) < 0.002
    assert len(interceptor.queue) == 2000
    assert interceptor.alert_count == 0


def test_hook_fail_open_when_queue_crashes(monkeypatch):
    interceptor = TraceInterceptor()

    def boom(event):
        raise RuntimeError("queue down")

    monkeypatch.setattr(interceptor.queue, "enqueue", boom)
    for _ in range(50):
        interceptor.on_tool_executed(make_trace())  # must never raise
    assert interceptor.alert_count == 50
    assert "RuntimeError: queue down" in interceptor.alerts[-1]["error"]
    interceptor.close()


def test_hook_fail_open_when_filter_crashes(monkeypatch):
    interceptor = TraceInterceptor()

    def boom(trace):
        raise ValueError("filter down")

    monkeypatch.setattr(interceptor._filter, "evaluate", boom)
    for _ in range(10):
        interceptor.on_tool_executed(make_trace())
    assert interceptor.alert_count == 10
    interceptor.close()


def test_hook_enqueue_returns_structured_rejection_on_crash(monkeypatch):
    interceptor = TraceInterceptor()

    def boom(event):
        raise RuntimeError("queue down")

    monkeypatch.setattr(interceptor.queue, "enqueue", boom)
    result = interceptor.enqueue(make_event("evt_x"))
    assert isinstance(result, EnqueueResult)
    assert not result.accepted
    assert result.reason == "ERR_INTERCEPTOR_INTERNAL"
    interceptor.close()


def test_hook_hot_plug_toggle():
    interceptor = TraceInterceptor()
    try:
        interceptor.set_enabled(False)
        interceptor.on_tool_executed(make_trace())
        assert len(interceptor.queue) == 0
        assert interceptor.rejection_count == 0  # disabled ≠ rejected
        interceptor.set_enabled(True)
        interceptor.on_tool_executed(make_trace())
        assert len(interceptor.queue) == 1
    finally:
        interceptor.close()


def test_hook_records_structured_reject_reasons():
    interceptor = TraceInterceptor()
    try:
        interceptor.on_tool_executed(
            make_trace(execution_status=ExecutionStatus.ERROR)
        )
        interceptor.on_tool_executed(
            make_trace(same_task_invoke_count=1, explicit_registrable=False)
        )
        reasons = [r["reason"] for r in interceptor.rejections]
        assert reasons == ["FILTER_NOT_SUCCESS", "FILTER_INSUFFICIENT_INVOKE_COUNT"]
        assert interceptor.rejection_count == 2
        assert len(interceptor.queue) == 0
    finally:
        interceptor.close()


def test_default_capacity_is_ten_thousand():
    assert InterceptorConfig().capacity == 10_000
    assert WALRingQueue().capacity == 10_000


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
