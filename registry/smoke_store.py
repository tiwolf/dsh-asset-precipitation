"""SQLite persistence of sandbox smoke results per tool and version (T7.3 feed).

The sanitization gate records every real ``SandboxSmokeRunner`` verdict here,
keyed by ``(tool_id, version)`` so upgrading a tool never destroys the smoke
history of earlier versions. ``all_latest`` keeps the legacy one-row-per-tool
map (newest row), while ``all_versions`` exposes every stored version so the
dashboard lineage page can show each node's own report.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from core.interfaces import ISmokeReportStore
from core.models import SmokeTestResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS smoke_reports (
    tool_id     TEXT NOT NULL,
    version     TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL,
    PRIMARY KEY (tool_id, version)
);
"""


class SqliteSmokeReportStore(ISmokeReportStore):
    """``ISmokeReportStore`` on SQLite (in-memory or file-backed).

    :param db_path: file path, or ``":memory:"`` for an ephemeral store.
    """

    def __init__(self, db_path: str = ":memory:") -> None:
        """Open (creating when missing) the smoke-report database."""
        self._db_path = db_path
        self._conn = sqlite3.connect(db_path)
        self._migrate_legacy_schema()
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def _migrate_legacy_schema(self) -> None:
        """Upgrade an old ``tool_id``-primary-key table in place."""
        columns = self._conn.execute("PRAGMA table_info(smoke_reports)").fetchall()
        if not columns:
            return
        pk_columns = [row[1] for row in sorted((r for r in columns if r[5] > 0), key=lambda r: r[5])]
        has_version = any(row[1] == "version" for row in columns)
        if has_version and len(pk_columns) >= 2:
            return
        self._conn.executescript(
            """
            ALTER TABLE smoke_reports RENAME TO smoke_reports_legacy;
            CREATE TABLE smoke_reports (
                tool_id     TEXT NOT NULL,
                version     TEXT NOT NULL DEFAULT '',
                result_json TEXT NOT NULL,
                PRIMARY KEY (tool_id, version)
            );
            INSERT OR REPLACE INTO smoke_reports (tool_id, version, result_json)
                SELECT tool_id, '', result_json FROM smoke_reports_legacy ORDER BY rowid;
            DROP TABLE smoke_reports_legacy;
            """
        )

    @staticmethod
    def _version_key(version: str | None) -> str:
        return version or ""

    def record(self, tool_id: str, result: SmokeTestResult, version: str | None = None) -> None:
        """Store the smoke result for ``tool_id`` at ``version``.

        Re-recording the same tool/version replaces that slot only; other
        versions stay untouched.

        :param tool_id: asset identifier the result belongs to.
        :param result: the smoke verdict to persist.
        :param version: asset version; ``None`` uses the tool-wide slot.
        """
        key_version = self._version_key(version)
        self._conn.execute(
            "INSERT INTO smoke_reports (tool_id, version, result_json) VALUES (?, ?, ?) "
            "ON CONFLICT(tool_id, version) DO UPDATE SET result_json = excluded.result_json",
            (tool_id, key_version, result.model_dump_json()),
        )
        self._conn.commit()

    def get(self, tool_id: str, version: str | None = None) -> SmokeTestResult | None:
        """The stored result for ``tool_id``.

        With ``version=None`` the newest row for the tool wins (legacy
        behaviour); with an explicit version that exact slot is returned.

        :param tool_id: asset identifier.
        :param version: optional exact version filter.
        """
        if version is None:
            row = self._conn.execute(
                "SELECT result_json FROM smoke_reports WHERE tool_id = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (tool_id,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT result_json FROM smoke_reports WHERE tool_id = ? AND version = ?",
                (tool_id, self._version_key(version)),
            ).fetchone()
        if row is None:
            return None
        return SmokeTestResult.model_validate_json(row[0])

    def all_latest(self) -> dict[str, SmokeTestResult]:
        """Every stored ``tool_id -> latest result`` pair."""
        rows = self._conn.execute(
            "SELECT a.tool_id, a.result_json FROM smoke_reports a "
            "WHERE a.rowid = (SELECT MAX(b.rowid) FROM smoke_reports b WHERE b.tool_id = a.tool_id)"
        ).fetchall()
        return {tool_id: SmokeTestResult.model_validate_json(payload) for tool_id, payload in rows}

    def all_versions(self) -> dict[str, SmokeTestResult]:
        """Every stored report keyed ``tool_id:version`` (unversioned rows as ``tool_id``)."""
        rows = self._conn.execute(
            "SELECT tool_id, version, result_json FROM smoke_reports ORDER BY rowid"
        ).fetchall()
        return {
            (f"{tool_id}:{version}" if version else tool_id): SmokeTestResult.model_validate_json(payload)
            for tool_id, version, payload in rows
        }

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    @property
    def db_path(self) -> Path | str:
        """The database path this store was opened with."""
        return self._db_path
