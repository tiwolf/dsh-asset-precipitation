"""T6.2 tamper-evident audit chain + ROI statistics.

Audit writer contract (ARCHITECTURE_CONTRACTS.md §五):

- Append-only: records are never edited or deleted; the chain is forward
  hashed — ``record_hash = SHA-256(prev_record_hash + canonical_json(record))``.
- Every ``sanitized_detail`` passes through the sanitizer redactor before
  writing: zero plaintext secrets ever reach the audit sink.
- Durable append-only: :class:`SqliteAuditLog` commits every record to
  SQLite without deleting history; :class:`AuditWriter` defaults to one
  record per append so a crash never drops buffered records and resumes the
  sequence/hash chain from the persisted log on restart.
- :class:`RingBufferSink` remains a bounded ring for ephemeral/demo use; it
  evicts oldest rows beyond ``capacity`` and must not back a durable chain.
- :meth:`AuditChain.verify_chain_integrity` recomputes every hash and
  reports the first divergence (or ``None`` when the chain is intact).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core.errors import PrecipitationError
from core.interfaces import IAuditSink, utcnow
from core.models import (
    GENESIS_HASH,
    AuditActor,
    AuditRecord,
    AuditTarget,
    InvocationRecord,
    NamespaceROI,
    ROIReport,
    ToolROI,
)
from dedup.exact import canonical_json
from sanitizer.redactor import RedactionResult, SecretRedactor

_MAX_HASH = "f" * 64


def _record_hash(prev_hash: str, payload: dict) -> str:
    """Forward hash of one record: SHA-256(prev + canonical_json(payload))."""
    canonical = canonical_json(payload)
    return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()


def _payload_of(record: AuditRecord) -> dict:
    """The canonical payload a record's hash covers (model minus hashes)."""
    return {
        "audit_id": record.audit_id,
        "prev_record_hash": record.prev_record_hash,
        "timestamp": record.timestamp.isoformat(),
        "event_type": record.event_type,
        "actor": record.actor.model_dump(mode="json"),
        "target": record.target.model_dump(mode="json"),
        "sanitized_detail": record.sanitized_detail,
    }


class RingBufferSink(IAuditSink):
    """SQLite-backed local disk ring buffer for audit records (T6.2).

    Append-only inserts; when ``capacity`` is exceeded the oldest rows are
    overwritten (ring semantics). :meth:`verify_chain` replays the stored
    chain for integrity checks.
    """

    def __init__(self, db_path: str | Path, capacity: int = 10000) -> None:
        """Create or open the ring-buffer database.

        :param db_path: SQLite file location.
        :param capacity: maximum retained rows (oldest evicted on overflow).
        """
        if capacity <= 0:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG", f"capacity must be positive, got {capacity}"
            )
        self._path = str(db_path)
        self._capacity = capacity
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS audit_ring (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                payload TEXT NOT NULL
            )"""
        )
        self._conn.commit()

    def append(self, record: dict) -> None:
        """Append one serialized record; evict oldest beyond capacity."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_ring (payload) VALUES (?)",
                (json.dumps(record, sort_keys=True, ensure_ascii=False),),
            )
            count = self._conn.execute("SELECT COUNT(*) FROM audit_ring").fetchone()[0]
            if count > self._capacity:
                self._conn.execute(
                    "DELETE FROM audit_ring WHERE seq NOT IN ("
                    "SELECT seq FROM audit_ring ORDER BY seq DESC LIMIT ?)",
                    (self._capacity,),
                )
            self._conn.commit()

    def verify_chain(self, records: list[dict]) -> bool:
        """Recompute the forward hash chain over ``records``."""
        return AuditChain.verify_records(records) is None

    def all_records(self) -> list[dict]:
        """Every retained record in insertion order (ring order)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM audit_ring ORDER BY seq"
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()


class SqliteAuditLog(IAuditSink):
    """Durable append-only SQLite audit log (T6.2).

    Every :meth:`append` inserts one row and commits immediately; rows are
    never deleted or updated. :meth:`all_records` returns the complete
    persisted chain in insertion order for verification and recovery.
    """

    def __init__(self, db_path: str | Path) -> None:
        """Open or create the durable audit log at ``db_path``."""
        self._path = str(db_path)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS audit_log (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                payload TEXT NOT NULL
            )"""
        )
        self._conn.commit()

    def append(self, record: dict) -> None:
        """Append one serialized record and commit it to disk."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log (payload) VALUES (?)",
                (json.dumps(record, sort_keys=True, ensure_ascii=False),),
            )
            self._conn.commit()

    def verify_chain(self, records: list[dict]) -> bool:
        """Recompute the forward hash chain over ``records``."""
        return AuditChain.verify_records(records) is None

    def all_records(self) -> list[dict]:
        """Every persisted record in insertion order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM audit_log ORDER BY seq"
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def last_record(self) -> dict | None:
        """Latest persisted record, or ``None`` when the log is empty.

        Cheap probe used by a long-lived writer to adopt records appended to
        the same database by another process (e.g. the bridge CLI).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM audit_log ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()


class AuditChain:
    """Pure verification over a list of record dicts (no storage)."""

    @staticmethod
    def verify_records(records: list[dict]) -> int | None:
        """Recompute the chain; return the first divergent index or ``None``.

        :param records: record dicts in chain order (genesis prev = ``"0"*64``).
        :returns: index of the first record whose stored ``record_hash`` does
            not match the recomputed forward hash, or ``None`` when intact.
        """
        prev = GENESIS_HASH
        for index, record in enumerate(records):
            stored = record.get("record_hash")
            if record.get("prev_record_hash") != prev:
                return index
            # The forward hash covers the record minus its own record_hash
            # (mirrors AuditWriter._payload_of, which excludes record_hash).
            payload = {k: v for k, v in record.items() if k != "record_hash"}
            recomputed = _record_hash(prev, payload)
            if stored != recomputed:
                return index
            prev = stored if isinstance(stored, str) else prev
        return None

    @staticmethod
    def verify_chain_integrity(records: list[dict]) -> bool:
        """Convenience boolean over :meth:`verify_records`."""
        return AuditChain.verify_records(records) is None


class AuditWriter:
    """Append-only audit writer with hash chain, batching and redaction (T6.2).

    :param sink: durable destination (ring buffer or custom sink).
    :param redactor: sanitizer redactor applied to every ``detail`` payload
        before hashing/writing — zero plaintext secrets reach the sink.
    :param batch_size: flush threshold; ``flush(force=True)`` writes early.
    """

    def __init__(
        self,
        sink: IAuditSink,
        redactor: SecretRedactor | None = None,
        batch_size: int = 1,
    ) -> None:
        """Create the writer.

        :param sink: durable audit destination.
        :param redactor: redactor for detail payloads (default: built-in rules).
        :param batch_size: records buffered before auto-flush (>= 1).
        """
        if batch_size <= 0:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG", f"batch_size must be positive, got {batch_size}"
            )
        self._sink = sink
        self._redactor = redactor or SecretRedactor()
        self._batch_size = batch_size
        self._lock = threading.Lock()
        self._buffer: list[dict] = []
        self._prev_hash = GENESIS_HASH
        self._records: list[dict] = []  # in-memory mirror for chain verification
        self._seq = 0
        # Resume the chain from persisted records so a restarted writer does
        # not restart seq/hash from genesis and break the existing log.
        reader = getattr(sink, "all_records", None)
        if callable(reader):
            try:
                existing = list(reader())
            except Exception:
                existing = []
            if existing:
                self._records = existing
                last_hash = existing[-1].get("record_hash")
                if isinstance(last_hash, str) and last_hash:
                    self._prev_hash = last_hash
                for record in existing:
                    audit_id = record.get("audit_id")
                    if isinstance(audit_id, str) and audit_id.startswith("aud_"):
                        try:
                            self._seq = max(self._seq, int(audit_id[4:]))
                        except ValueError:
                            pass
                self._seq = max(self._seq, len(existing))

    @property
    def prev_hash(self) -> str:
        """Forward hash of the last written record (genesis before any)."""
        with self._lock:
            return self._prev_hash

    def append(
        self,
        event_type: str,
        actor: AuditActor,
        target: AuditTarget,
        detail: dict,
        timestamp: datetime | None = None,
    ) -> AuditRecord:
        """Build, hash, sanitize-buffer one audit record.

        :param event_type: event kind (e.g. ``TOOL_PRECIPITATED``).
        :param actor: who triggered the event.
        :param target: affected asset/namespace.
        :param detail: raw detail payload — redacted before hashing.
        :param timestamp: event time (default: now).
        :returns: the :class:`AuditRecord` with computed hashes.
        """
        if not event_type:
            raise PrecipitationError("ERR_CALLER_INPUT_INVALID_ARG", "event_type must not be empty")
        sanitized = self._sanitize_detail(detail)
        with self._lock:
            self._sync_from_sink_locked()
            self._seq += 1
            audit_id = f"aud_{self._seq:08d}"
            ts = timestamp or utcnow()
            # Construct with a syntactically valid placeholder hash so the
            # model validates; the real forward hash is computed from the
            # serialized payload (minus record_hash) and swapped in below —
            # mirroring AuditChain.verify_records exactly.
            record = AuditRecord(
                audit_id=audit_id,
                prev_record_hash=self._prev_hash,
                record_hash=GENESIS_HASH,
                timestamp=ts,
                event_type=event_type,
                actor=actor,
                target=target,
                sanitized_detail=sanitized,
            )
            stored = record.model_dump(mode="json")
            payload = {k: v for k, v in stored.items() if k != "record_hash"}
            record_hash = _record_hash(self._prev_hash, payload)
            record = record.model_copy(update={"record_hash": record_hash})
            stored = record.model_dump(mode="json")
            self._buffer.append(stored)
            self._records.append(stored)
            self._prev_hash = record_hash
            if len(self._buffer) >= self._batch_size:
                self._flush_locked()
            return record

    def _sync_from_sink_locked(self) -> None:
        """Adopt a sink chain extended by another writer since our last append.

        Only runs while nothing is buffered: buffered records belong to this
        writer's chain and must be flushed before the sink can be re-read.
        Sinks without ``last_record`` (e.g. :class:`RingBufferSink`) keep the
        in-memory chain unchanged.
        """
        if self._buffer:
            return
        reader = getattr(self._sink, "last_record", None)
        if not callable(reader):
            return
        try:
            last = reader()
        except Exception:
            # A probe failure keeps the local chain; the next write still
            # goes through the sink and a broken sink surfaces there.
            return
        if not isinstance(last, dict):
            return
        last_hash = last.get("record_hash")
        if not isinstance(last_hash, str) or not last_hash:
            return
        if last_hash == self._prev_hash:
            return
        self._prev_hash = last_hash
        audit_id = last.get("audit_id")
        if isinstance(audit_id, str) and audit_id.startswith("aud_"):
            try:
                self._seq = max(self._seq, int(audit_id[4:]))
            except ValueError:
                pass

    def _sanitize_detail(self, detail: dict) -> dict:
        """Redact every string leaf of ``detail``; structure preserved."""
        return {
            key: self._redact_leaf(value) for key, value in detail.items()
        }

    def _redact_leaf(self, value: object) -> object:
        """Recursively redact strings inside a detail payload."""
        if isinstance(value, str):
            result: RedactionResult = self._redactor.redact(value, tool_name="audit")
            return result.text
        if isinstance(value, dict):
            return {k: self._redact_leaf(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._redact_leaf(v) for v in value]
        return value

    def flush(self, force: bool = False) -> int:
        """Push buffered records to the sink.

        :param force: when False, flushes only when the batch is full.
        :returns: number of records written.
        """
        with self._lock:
            if not force and len(self._buffer) < self._batch_size:
                return 0
            return self._flush_locked()

    def _flush_locked(self) -> int:
        """Write the buffer to the sink (caller holds the lock)."""
        if not self._buffer:
            return 0
        batch = self._buffer
        self._buffer = []
        for record in batch:
            self._sink.append(record)
        return len(batch)

    def verify_chain_integrity(self, records: list[dict] | None = None) -> bool:
        """Verify the hash chain over written records (or an explicit list).

        :param records: explicit record list; defaults to the persisted sink
            chain when the sink exposes :meth:`all_records` (after flushing
            pending records), otherwise the in-memory mirror.
        :returns: ``True`` when the chain is intact.
        """
        if records is not None:
            return AuditChain.verify_chain_integrity(records)
        reader = getattr(self._sink, "all_records", None)
        if callable(reader):
            self.flush(force=True)
            return AuditChain.verify_chain_integrity(list(reader()))
        return AuditChain.verify_chain_integrity(self._records)

    def written_records(self) -> list[dict]:
        """Every record appended so far, in chain order."""
        with self._lock:
            return list(self._records)


class ROIReporter:
    """ROI aggregation over invocation records (T6.2).

    :param invocations: invocation history to aggregate (append via
        :meth:`record`).
    """

    def __init__(self, invocations: list[InvocationRecord] | None = None) -> None:
        """Create the reporter.

        :param invocations: initial invocation history.
        """
        self._invocations: list[InvocationRecord] = list(invocations or [])

    @property
    def invocations(self) -> list[InvocationRecord]:
        """A snapshot of the invocation history (read plane for dashboards)."""
        return list(self._invocations)

    def record(self, invocation: InvocationRecord) -> None:
        """Append one invocation observation."""
        self._invocations.append(invocation)

    def report(
        self, window_start: datetime, window_end: datetime
    ) -> ROIReport:
        """Aggregate reuse/success/token-savings per tool and namespace.

        :param window_start: inclusive window start.
        :param window_end: exclusive window end.
        :returns: :class:`ROIReport` with per-tool and per-namespace rows.
        """
        in_window = [
            inv
            for inv in self._invocations
            if window_start <= inv.timestamp < window_end
        ]
        by_tool: dict[str, list[InvocationRecord]] = {}
        by_namespace: dict[str, list[InvocationRecord]] = {}
        for inv in in_window:
            by_tool.setdefault(inv.tool_id, []).append(inv)
            by_namespace.setdefault(inv.namespace, []).append(inv)

        tools = [
            ToolROI(
                tool_id=tool_id,
                reuse_count=len(rows),
                success_rate=sum(1 for r in rows if r.success) / len(rows),
                estimated_tokens_saved=sum(r.tokens_saved for r in rows),
            )
            for tool_id, rows in sorted(by_tool.items())
        ]
        namespaces = [
            NamespaceROI(
                namespace=ns,
                tool_count=len({r.tool_id for r in rows}),
                reuse_count=len(rows),
                success_rate=sum(1 for r in rows if r.success) / len(rows),
                estimated_tokens_saved=sum(r.tokens_saved for r in rows),
            )
            for ns, rows in sorted(by_namespace.items())
        ]
        return ROIReport(
            window_start=window_start,
            window_end=window_end,
            tools=tools,
            namespaces=namespaces,
        )


def ring_buffer_records(sink: RingBufferSink) -> list[dict]:
    """Convenience: read every retained record from a ring-buffer sink."""
    return sink.all_records()
