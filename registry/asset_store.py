"""T4.1 asset metadata store: SQLite (default) and PostgreSQL backends.

Both backends implement :class:`core.interfaces.IAssetStore`. SQLite is the
zero-dependency default (``:memory:`` when no path is given, which is what
the benchmark resolver constructs); PostgreSQL is a same-schema backend
activated with an explicit DSN and a driver, failing loud at construction
when the driver is unavailable instead of silently degrading.

Assets are stored as validated JSON payloads; metrics live in dedicated
columns so :meth:`SqliteAssetStore.increment_metric` can update atomically
without re-serializing the whole asset.
"""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

from core.errors import PrecipitationError
from core.interfaces import IAssetStore, utcnow
from core.models import ToolAsset, ToolMetrics, ToolStatus
from registry.bm25 import Bm25Config, Bm25Index, status_factor

_METRIC_FIELDS = (
    "hit_count",
    "invoke_count",
    "success_count",
    "consecutive_defect_failures",
    "avg_latency_ms",
    "last_used_at",
)

_ASSETS_TABLE = """
CREATE TABLE IF NOT EXISTS {name} (
    tool_id     TEXT NOT NULL,
    namespace   TEXT NOT NULL,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    status      TEXT NOT NULL,
    payload     TEXT NOT NULL,
    hit_count   INTEGER NOT NULL DEFAULT 0,
    invoke_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    consecutive_defect_failures INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms REAL NOT NULL DEFAULT 0,
    last_used_at TEXT,
    PRIMARY KEY (tool_id, version)
);
"""

_SCHEMA = _ASSETS_TABLE.format(name="assets") + """
CREATE INDEX IF NOT EXISTS assets_namespace_name_version
    ON assets (namespace, name, version);
CREATE INDEX IF NOT EXISTS assets_tool_id_rowid
    ON assets (tool_id);
CREATE TABLE IF NOT EXISTS vectors (
    tool_id TEXT PRIMARY KEY,
    vector  TEXT NOT NULL
);
"""


def _metrics_row(asset: ToolAsset) -> tuple:
    """Extract the six metric columns in schema order from one asset."""
    m = asset.metrics
    return (
        m.hit_count,
        m.invoke_count,
        m.success_count,
        m.consecutive_defect_failures,
        m.avg_latency_ms if m.avg_latency_ms is not None else 0.0,
        m.last_used_at.isoformat() if m.last_used_at else None,
    )


class SqliteAssetStore(IAssetStore):
    """SQLite-backed asset registry (T4.1 default backend)."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        """Open (or create) the SQLite registry.

        :param path: database file path, or ``":memory:"`` for an ephemeral
            registry (the benchmark default).
        """
        self._path = str(path)
        self._conn = sqlite3.connect(self._path)
        self._migrate_pk_if_needed()
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def _migrate_pk_if_needed(self) -> None:
        """Rebuild a legacy single-column ``tool_id`` table to a composite key.

        Early registries used ``PRIMARY KEY (tool_id)`` so an upgrade replaced
        the previous version's row. The migration copies every row into the
        new ``(tool_id, version)`` table without losing the most recently
        written version per ``tool_id``.
        """
        cols = self._conn.execute("PRAGMA table_info(assets)").fetchall()
        if not cols:
            return
        pk_cols = [row[1] for row in sorted((c for c in cols if c[5]), key=lambda c: c[5])]
        if pk_cols != ["tool_id"]:
            return
        self._conn.execute("ALTER TABLE assets RENAME TO assets_legacy")
        self._conn.execute(_ASSETS_TABLE.format(name="assets"))
        self._conn.execute(
            """
            INSERT OR REPLACE INTO assets (tool_id, namespace, name, version, status,
                payload, hit_count, invoke_count, success_count,
                consecutive_defect_failures, avg_latency_ms, last_used_at)
            SELECT tool_id, namespace, name, version, status,
                payload, hit_count, invoke_count, success_count,
                consecutive_defect_failures, avg_latency_ms, last_used_at
            FROM assets_legacy
            """
        )
        self._conn.execute("DROP TABLE assets_legacy")
        self._conn.commit()

    # -- IAssetStore: CRUD -----------------------------------------------------

    def upsert_asset(self, asset: ToolAsset) -> None:
        """Insert or replace one asset and its metric columns.

        :param asset: contract-valid normalized asset.
        """
        payload = asset.model_dump_json()
        metrics = _metrics_row(asset)
        self._conn.execute(
            """
            INSERT INTO assets (tool_id, namespace, name, version, status,
                                payload, hit_count, invoke_count, success_count,
                                consecutive_defect_failures, avg_latency_ms,
                                last_used_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tool_id, version) DO UPDATE SET
                namespace=excluded.namespace, name=excluded.name,
                status=excluded.status,
                payload=excluded.payload, hit_count=excluded.hit_count,
                invoke_count=excluded.invoke_count,
                success_count=excluded.success_count,
                consecutive_defect_failures=excluded.consecutive_defect_failures,
                avg_latency_ms=excluded.avg_latency_ms,
                last_used_at=excluded.last_used_at
            """,
            (
                asset.tool_id,
                asset.namespace,
                asset.name,
                asset.version,
                asset.status.value,
                payload,
                *metrics,
            ),
        )
        self._conn.commit()

    def get_asset(self, namespace: str, name: str, version: str) -> ToolAsset | None:
        """Fetch one asset by its natural key.

        :param namespace: asset namespace.
        :param name: tool name.
        :param version: semver string.
        :returns: the stored asset, or ``None`` when absent.
        """
        row = self._conn.execute(
            "SELECT payload FROM assets WHERE namespace=? AND name=? AND version=?",
            (namespace, name, version),
        ).fetchone()
        return ToolAsset.model_validate_json(row[0]) if row else None

    def list_assets(
        self, namespace: str | None = None, status: ToolStatus | None = None
    ) -> list[ToolAsset]:
        """List the current (latest) version of each asset.

        Historical versions stay queryable through :meth:`get_asset`; listing
        returns the most recently written version per ``tool_id`` so retrieval
        and overview counts never duplicate a tool family.

        :param namespace: exact namespace filter (``None`` = all).
        :param status: lifecycle status filter (``None`` = all).
        :returns: assets ordered by tool_id for determinism.
        """
        query = "SELECT payload FROM assets"
        clauses: list[str] = []
        params: list[object] = []
        if namespace is not None:
            clauses.append("namespace=?")
            params.append(namespace)
        if status is not None:
            clauses.append("status=?")
            params.append(status.value)
        clauses.append(
            "rowid = (SELECT MAX(b.rowid) FROM assets b WHERE b.tool_id = assets.tool_id)"
        )
        query += " WHERE " + " AND ".join(clauses) + " ORDER BY tool_id"
        return [
            ToolAsset.model_validate_json(row[0])
            for row in self._conn.execute(query, params)
        ]

    def increment_metric(
        self,
        tool_id: str,
        field: str,
        amount: int = 1,
        namespace: str | None = None,
    ) -> ToolMetrics:
        """Atomically bump one integer metric column and return fresh metrics.

        :param tool_id: target asset.
        :param field: one of the six metric columns (``avg_latency_ms`` and
            ``last_used_at`` are stored as-is, amounts still apply).
        :param amount: signed delta.
        :param namespace: optional namespace disambiguator when one tool
            fingerprint exists in several namespaces.
        :returns: the asset's metrics after the update.
        :raises PrecipitationError: ``ERR_CALLER_INPUT_INVALID_ARG`` for an
            unknown field or missing asset.
        """
        if field not in _METRIC_FIELDS:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"unknown metric field {field!r}",
            )
        if namespace is None:
            row = self._conn.execute(
                "SELECT rowid, payload FROM assets WHERE tool_id=? ORDER BY rowid DESC LIMIT 1",
                (tool_id,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT rowid, payload FROM assets WHERE tool_id=? AND namespace=? "
                "ORDER BY rowid DESC LIMIT 1",
                (tool_id, namespace),
            ).fetchone()
        if row is None:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG", f"unknown tool_id {tool_id!r}"
            )
        payload = json.loads(row[1])
        metrics = payload.setdefault("metrics", {})
        if field == "last_used_at":
            new_value = utcnow().isoformat()
            metrics[field] = new_value
        else:
            new_value = metrics.get(field, 0) + amount
            metrics[field] = new_value
        payload["metrics"] = metrics
        # Keep the JSON payload and the query columns consistent in one write.
        self._conn.execute(
            f"UPDATE assets SET {field} = ?, payload = ? WHERE rowid=?",
            (new_value, json.dumps(payload), row[0]),
        )
        self._conn.commit()
        return ToolMetrics.model_validate(metrics)

    # -- IAssetStore: retrieval --------------------------------------------------

    def search_bm25(
        self,
        query: str,
        top_k: int,
        candidate_assets: list[ToolAsset] | None = None,
    ) -> list[ToolAsset]:
        """BM25-ranked retrieval with T4.3 status policy applied.

        :param query: raw query text.
        :param top_k: maximum results.
        :param candidate_assets: optional pre-filtered pool (stored assets
            are used when omitted).
        :returns: assets ranked by ``bm25 score × status factor``;
            ``Quarantined`` assets never appear.
        """
        pool = candidate_assets if candidate_assets is not None else self.list_assets()
        index = Bm25Index()
        index.build(pool)
        ranked = index.search(query, top_k=len(pool))
        by_id = {asset.tool_id: asset for asset in pool}
        results: list[tuple[str, float]] = []
        for tool_id, score in ranked:
            asset = by_id[tool_id]
            factor = status_factor(asset.status, index.config)
            if factor is None:
                continue
            results.append((tool_id, score * factor))
        results.sort(key=lambda pair: (-pair[1], pair[0]))
        return [by_id[tool_id] for tool_id, _ in results[:top_k]]

    def upsert_vector(self, tool_id: str, vector: list[float]) -> None:
        """Store or replace one embedding vector.

        :param tool_id: asset the vector belongs to.
        :param vector: dense embedding.
        """
        self._conn.execute(
            "INSERT INTO vectors (tool_id, vector) VALUES (?, ?) "
            "ON CONFLICT(tool_id) DO UPDATE SET vector=excluded.vector",
            (tool_id, json.dumps(vector)),
        )
        self._conn.commit()

    def search_vector(self, query_vector: list[float], top_k: int) -> list[tuple[str, float]]:
        """Cosine-similarity vector search over stored embeddings.

        :param query_vector: query embedding.
        :param top_k: maximum results.
        :returns: ``(tool_id, cosine_score)`` pairs, descending score.
        """
        rows = self._conn.execute("SELECT tool_id, vector FROM vectors").fetchall()
        scored: list[tuple[str, float]] = []
        for tool_id, raw in rows:
            vector = json.loads(raw)
            scored.append((tool_id, _cosine(query_vector, vector)))
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:top_k]

    # -- lifecycle ---------------------------------------------------------------

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two equal-length vectors (0.0 on mismatch)."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class PostgresAssetStore(SqliteAssetStore):
    """PostgreSQL backend skeleton (T4.1 dual-mode target).

    The SQL surface mirrors the SQLite schema; activation requires an
    explicit DSN and an installed driver. Without them construction fails
    loud (:class:`PrecipitationError` ``ERR_SYS_STORAGE_DOWN``) rather than
    silently falling back — a registry that cannot be reached must not be
    mistaken for an empty one.
    """

    def __init__(self, dsn: str | None = None) -> None:
        """Resolve the driver and connection.

        :param dsn: PostgreSQL DSN; required.
        :raises PrecipitationError: when no DSN is given or no driver is
            installed (``ERR_SYS_STORAGE_DOWN``).
        """
        if dsn is None:
            raise PrecipitationError(
                "ERR_SYS_STORAGE_DOWN",
                "PostgresAssetStore requires an explicit DSN",
            )
        try:
            import psycopg2  # noqa: F401  (driver presence probe)
        except ImportError as exc:
            raise PrecipitationError(
                "ERR_SYS_STORAGE_DOWN",
                f"PostgreSQL driver unavailable: {exc}",
            ) from exc
        raise PrecipitationError(
            "ERR_SYS_STORAGE_DOWN",
            "PostgreSQL backend is a Session 4 skeleton; no live pool is "
            "wired yet — refusing to impersonate a usable registry",
        )
