"""T1.3 memory ring buffer with a disk write-ahead log (WAL).

Backpressure contract (ARCHITECTURE_CONTRACTS.md §二.1): when the buffer is
full, evict ``LOW`` events first, then ``DUPLICATE``, then ``HIGH``; ties are
broken by insertion order. Every enqueue/eviction/ack is journalled to the
WAL as JSONL so a restarted process recovers the un-acked events without
losing them. WAL write failures degrade to memory-only (a warning is recorded
on :attr:`wal_errors`) but never break capture.
"""

from __future__ import annotations

import heapq
import json
import threading
from pathlib import Path
from typing import Callable

from core.models import EnqueueResult, EventPriority, PrecipitationEvent


class WALRingQueue:
    """Priority-aware ring buffer with optional JSONL write-ahead logging."""

    def __init__(
        self,
        capacity: int = 10_000,
        wal_path: str | Path | None = None,
        flush_wal: bool = True,
        async_flush: bool = False,
        flush_interval_s: float = 0.05,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._capacity = capacity
        self._heaps: dict[EventPriority, list[tuple[int, str, PrecipitationEvent]]] = {
            p: [] for p in EventPriority
        }
        self._seq = 0
        self._lock = threading.Lock()
        self._leased_entries: dict[str, tuple[int, str, PrecipitationEvent]] = {}
        self._wal: object | None = None
        self._flush_wal = flush_wal
        self._async_flush = async_flush and flush_wal
        self._flush_interval_s = flush_interval_s
        self._flush_wakeup = threading.Event()
        self._flush_stop = threading.Event()
        self._wal_dirty = False
        self._flusher_thread: threading.Thread | None = None
        self.enqueued_count = 0
        self.evicted_count = 0
        self.acked_count = 0
        self.wal_errors: list[str] = []
        self._consumer_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.delivered_count = 0
        if wal_path is not None:
            self._wal_path = Path(wal_path)
            self._wal_path.parent.mkdir(parents=True, exist_ok=True)
            self._wal = open(self._wal_path, "a", encoding="utf-8")
            if self._async_flush:
                self._flusher_thread = threading.Thread(
                    target=self._flush_loop, name="wal-async-flusher", daemon=True
                )
                self._flusher_thread.start()
        else:
            self._wal_path = None

    # -- public surface -----------------------------------------------------

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        return sum(len(h) for h in self._heaps.values())

    def enqueue(self, event: PrecipitationEvent) -> EnqueueResult:
        """Accept ``event``, evicting lowest-priority entries when full.

        :param event: event produced by the trigger filter.
        :returns: acceptance result including evicted event ids; never raises.
        """
        try:
            with self._lock:
                evicted: list[str] = []
                if len(self) >= self._capacity:
                    lowest_rank = min(
                        p.eviction_rank for p in self._heaps if self._heaps[p]
                    )
                    if event.priority.eviction_rank < lowest_rank:
                        # The incoming event is less important than every
                        # queued event: drop it instead of evicting a HIGH.
                        return EnqueueResult(
                            accepted=False,
                            event_id=event.event_id,
                            queue_depth=len(self),
                            evicted_event_ids=[],
                            reason="ERR_QUEUE_BACKPRESSURE",
                        )
                while len(self) >= self._capacity:
                    victim = self._pop_lowest_locked()
                    if victim is None:
                        break
                    evicted.append(victim.event_id)
                    self._wal_write_locked({"op": "evict", "event_id": victim.event_id})
                seq = self._seq
                self._seq += 1
                heapq.heappush(self._heaps[event.priority], (seq, event.event_id, event))
                self._wal_write_locked(
                    {"op": "append", "seq": seq, "event": event.model_dump(mode="json")}
                )
                self.enqueued_count += 1
                self.evicted_count += len(evicted)
                return EnqueueResult(
                    accepted=True,
                    event_id=event.event_id,
                    queue_depth=len(self),
                    evicted_event_ids=evicted,
                )
        except Exception as exc:  # Fail-open capture path: never raise outward.
            self.wal_errors.append(f"enqueue: {type(exc).__name__}: {exc}")
            return EnqueueResult(accepted=False, reason="ERR_QUEUE_INTERNAL")

    def drain_for_processing(self, max_events: int) -> list[PrecipitationEvent]:
        """Pop up to ``max_events`` oldest events and ack them in the WAL.

        :param max_events: batch size limit (must be >= 1).
        :returns: events in insertion order.
        """
        if max_events < 1:
            return []
        popped: list[tuple[int, str, PrecipitationEvent]] = []
        with self._lock:
            for _ in range(min(max_events, len(self))):
                entry = self._pop_oldest_locked()
                if entry is None:
                    break
                popped.append(entry)
                self._wal_write_locked({"op": "ack", "event_id": entry[1], "seq": entry[0]})
            self.acked_count += len(popped)
        return [entry[2] for entry in sorted(popped, key=lambda e: e[0])]

    def lease_events(self, max_events: int) -> list[PrecipitationEvent]:
        """Pop up to ``max_events`` oldest events **without** acking the WAL.

        The caller must call :meth:`ack_events` after the batch has been
        processed successfully, or :meth:`requeue_events` on failure. Events
        left leased at a crash stay un-acked in the WAL and are recovered on
        restart.
        """
        if max_events < 1:
            return []
        leased: list[tuple[int, str, PrecipitationEvent]] = []
        with self._lock:
            for _ in range(min(max_events, len(self))):
                entry = self._pop_oldest_locked()
                if entry is None:
                    break
                leased.append(entry)
        self._leased_entries = getattr(self, "_leased_entries", {})
        for entry in leased:
            self._leased_entries[entry[1]] = entry
        return [entry[2] for entry in sorted(leased, key=lambda e: e[0])]

    def ack_events(self, events: list[PrecipitationEvent]) -> int:
        """Write WAL ``ack`` records for events whose processing succeeded."""
        leased = getattr(self, "_leased_entries", {})
        count = 0
        with self._lock:
            for event in events:
                entry = leased.pop(event.event_id, None)
                if entry is None:
                    continue
                self._wal_write_locked({"op": "ack", "event_id": entry[1], "seq": entry[0]})
                count += 1
            self.acked_count += count
        return count

    def requeue_events(self, events: list[PrecipitationEvent]) -> int:
        """Return leased events to the queue after a failed batch (no new WAL append)."""
        leased = getattr(self, "_leased_entries", {})
        count = 0
        with self._lock:
            for event in events:
                entry = leased.pop(event.event_id, None)
                if entry is None:
                    continue
                self._push_back_locked(entry)
                count += 1
        return count

    def recover(self) -> int:
        """Replay the WAL, re-queuing every event that was never acked.

        :returns: number of events restored. Corrupt WAL lines are counted in
            :attr:`wal_errors` and skipped. Capacity is enforced with the same
            priority eviction as live enqueue.
        """
        if self._wal_path is None:
            return 0
        appends: dict[int, PrecipitationEvent] = {}
        acked: set[str] = set()
        evicted: set[str] = set()
        with open(self._wal_path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    self.wal_errors.append(f"recover: corrupt line skipped: {line[:80]!r}")
                    continue
                op = record.get("op")
                if op == "append":
                    appends[int(record["seq"])] = PrecipitationEvent.model_validate(record["event"])
                elif op == "ack":
                    acked.add(record["event_id"])
                elif op == "evict":
                    evicted.add(record["event_id"])
        restored = 0
        with self._lock:
            for seq in sorted(appends):
                event = appends[seq]
                if event.event_id in acked or event.event_id in evicted:
                    continue
                if len(self) >= self._capacity:
                    lowest_rank = min(
                        p.eviction_rank for p in self._heaps if self._heaps[p]
                    )
                    if event.priority.eviction_rank < lowest_rank:
                        self._wal_write_locked({"op": "evict", "event_id": event.event_id})
                        continue
                while len(self) >= self._capacity:
                    victim = self._pop_lowest_locked()
                    if victim is None:
                        break
                    self._wal_write_locked({"op": "evict", "event_id": victim.event_id})
                heapq.heappush(self._heaps[event.priority], (seq, event.event_id, event))
                self._seq = max(self._seq, seq + 1)
                restored += 1
        return restored

    def start_consumer(
        self,
        handler: Callable[[list[PrecipitationEvent]], None],
        batch_size: int = 64,
        poll_interval_s: float = 0.05,
        retry_interval_s: float = 0.2,
    ) -> None:
        """Start the background async consumer thread (idempotent).

        A batch is acked in the WAL only after ``handler`` returns without
        raising. On failure the events are re-queued and retried after
        ``retry_interval_s`` instead of being lost.
        """
        if self._consumer_thread is not None and self._consumer_thread.is_alive():
            return
        self._stop_event.clear()

        def loop() -> None:
            while not self._stop_event.is_set():
                leased = self.lease_events(batch_size)
                batch = leased
                if batch:
                    try:
                        handler(batch)
                        self.ack_events(batch)
                        self.delivered_count += len(batch)
                    except Exception as exc:
                        self.wal_errors.append(f"consumer: {type(exc).__name__}: {exc}")
                        self.requeue_events(batch)
                        self._stop_event.wait(retry_interval_s)
                else:
                    self._stop_event.wait(poll_interval_s)

        self._consumer_thread = threading.Thread(target=loop, name="wal-queue-consumer", daemon=True)
        self._consumer_thread.start()

    def stop_consumer(self, timeout_s: float = 2.0) -> None:
        """Signal the consumer thread to stop and join it."""
        self._stop_event.set()
        thread = self._consumer_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_s)
        self._consumer_thread = None

    def close(self) -> None:
        """Stop the consumer (if any) and close the WAL file handle."""
        self.stop_consumer()
        if self._flusher_thread is not None and self._flusher_thread.is_alive():
            self._flush_stop.set()
            self._flush_wakeup.set()
            self._flusher_thread.join(timeout=2.0)
            self._flusher_thread = None
        if self._async_flush:
            self._flush_now()
        if self._wal is not None:
            try:
                self._wal.close()  # type: ignore[union-attr]
            except OSError as exc:
                self.wal_errors.append(f"close: {exc}")
            self._wal = None

    # -- internals ----------------------------------------------------------

    def _pop_lowest_locked(self) -> PrecipitationEvent | None:
        for priority in (EventPriority.LOW, EventPriority.DUPLICATE, EventPriority.HIGH):
            heap = self._heaps[priority]
            if heap:
                return heapq.heappop(heap)[2]
        return None

    def _pop_oldest_locked(self) -> tuple[int, str, PrecipitationEvent] | None:
        best: tuple[int, str, PrecipitationEvent] | None = None
        for priority in EventPriority:
            heap = self._heaps[priority]
            if heap and (best is None or heap[0] < best):
                best = heap[0]
        if best is None:
            return None
        heapq.heappop(self._heaps[best[2].priority])
        return best

    def _push_back_locked(self, entry: tuple[int, str, PrecipitationEvent]) -> None:
        seq, event_id, event = entry
        while len(self) >= self._capacity:
            victim = self._pop_lowest_locked()
            if victim is None:
                break
            self._wal_write_locked({"op": "evict", "event_id": victim.event_id})
            self.evicted_count += 1
        heapq.heappush(self._heaps[event.priority], (seq, event_id, event))
        self._seq = max(self._seq, seq + 1)

    def _flush_loop(self) -> None:
        while not self._flush_stop.is_set():
            self._flush_wakeup.wait(timeout=self._flush_interval_s)
            self._flush_wakeup.clear()
            if self._flush_stop.is_set():
                break
            self._flush_now()

    def _flush_now(self) -> None:
        with self._lock:
            if self._wal is None or not self._wal_dirty:
                return
            try:
                self._wal.flush()  # type: ignore[union-attr]
                self._wal_dirty = False
            except OSError as exc:
                self.wal_errors.append(f"wal flush: {type(exc).__name__}: {exc}")

    def _wal_write_locked(self, record: dict) -> None:
        if self._wal is None:
            return
        try:
            self._wal.write(json.dumps(record, ensure_ascii=False) + "\n")  # type: ignore[union-attr]
            if self._async_flush:
                self._wal_dirty = True
                self._flush_wakeup.set()
            elif self._flush_wal:
                self._wal.flush()  # type: ignore[union-attr]
        except OSError as exc:
            self.wal_errors.append(f"wal: {type(exc).__name__}: {exc}")
