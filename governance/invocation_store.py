"""SQLite-backed invocation store for durable, cross-process ROI statistics."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from core.models import InvocationRecord


class SqliteInvocationStore:
    """Append-only invocation records shared by bridge writers and dashboard readers."""

    def __init__(self, db_path: str | Path) -> None:
        """Open (or create) the invocation database.

        :param db_path: SQLite database path (``:memory:`` for tests).
        """
        self._path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS invocations ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "tool_id TEXT NOT NULL, namespace TEXT NOT NULL, "
                "timestamp TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_invocations_tool_time "
                "ON invocations (tool_id, timestamp)"
            )
            self._conn.commit()

    def record(self, invocation: InvocationRecord) -> None:
        """Persist one invocation record."""
        payload = invocation.model_dump_json()
        with self._lock:
            self._conn.execute(
                "INSERT INTO invocations "
                "(tool_id, namespace, timestamp, payload) VALUES (?, ?, ?, ?)",
                (
                    invocation.tool_id,
                    invocation.namespace,
                    invocation.timestamp.isoformat(),
                    payload,
                ),
            )
            self._conn.commit()

    def list_invocations(
        self, namespace: str | None = None, tool_id: str | None = None
    ) -> list[InvocationRecord]:
        """List invocation records in write order with optional filters."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM invocations ORDER BY id"
            ).fetchall()
        invocations = [
            InvocationRecord.model_validate_json(row[0]) for row in rows
        ]
        if namespace is not None:
            invocations = [i for i in invocations if i.namespace == namespace]
        if tool_id is not None:
            invocations = [i for i in invocations if i.tool_id == tool_id]
        return invocations

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._conn.close()
