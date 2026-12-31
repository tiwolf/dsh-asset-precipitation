"""SQLite-backed review-event store surviving process restarts."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from core.models import ReviewEvent, ReviewEventType


class SqliteReviewStore:
    """Durable review-event table keyed by ``event_id``."""

    def __init__(self, db_path: str | Path) -> None:
        """Open (or create) the SQLite review-event database.

        :param db_path: SQLite database path (``:memory:`` for tests).
        """
        self._path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS review_events ("
                "event_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            self._conn.commit()

    def upsert_review_event(self, event: ReviewEvent) -> None:
        """Insert or replace one review event."""
        payload = event.model_dump_json()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO review_events (event_id, payload) VALUES (?, ?)",
                (event.event_id, payload),
            )
            self._conn.commit()

    def get_review_event(self, event_id: str) -> ReviewEvent | None:
        """Fetch one event by id (``None`` when absent)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM review_events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return ReviewEvent.model_validate_json(row[0]) if row else None

    def list_review_events(
        self, status: str | None = None, event_type: ReviewEventType | None = None
    ) -> list[ReviewEvent]:
        """List events with optional status/type filters."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM review_events ORDER BY rowid"
            ).fetchall()
        events = [ReviewEvent.model_validate_json(row[0]) for row in rows]
        if status is not None:
            events = [event for event in events if event.status == status]
        if event_type is not None:
            events = [event for event in events if event.event_type == event_type]
        return events

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._conn.close()
