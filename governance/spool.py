"""T6.5 Fail-Open degraded-event spool: never lose a capture, never leak one.

When the registry/storage is down (or the gate is unavailable), precipitation
events must not be dropped — they are spooled to a local JSONL file and
replayed once storage recovers. The spool is bound by the same red line as
the WAL queue: **zero plaintext secrets at rest**. By default only event
metadata plus a SHA-256 of the raw payload is persisted; the raw code/config
text is never written unless the caller supplies a ``transform`` that returns
sanitized content (e.g. the gate's redacted text).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

#: Metadata keys kept verbatim in a spool record.
_METADATA_KEYS = (
    "event_id",
    "timestamp",
    "priority",
    "task_id",
    "user_id",
    "namespace_hint",
    "tool_name",
    "protocol",
    "reason",
)

Transform = Callable[[dict[str, Any]], dict[str, Any]]


class DegradedEventSpool:
    """Append-only JSONL spool for events captured while degraded."""

    def __init__(
        self,
        path: str | Path,
        transform: Transform | None = None,
    ) -> None:
        """Create (or open) the spool file.

        :param path: JSONL file location; parent directories are created.
        :param transform: optional sanitizer applied to each record before
            it is written (must not return raw secrets); when omitted, only
            metadata + ``payload_sha256`` is persisted.
        """
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._transform = transform

    @property
    def path(self) -> Path:
        """The spool file location."""
        return self._path

    def record(self, event: dict[str, Any]) -> Path:
        """Append one degraded event to the spool.

        :param event: event payload dict (any keys; raw content is hashed,
            not stored, unless ``transform`` whitelists it).
        :returns: the spool file path.
        """
        record = self._sanitize(event)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True))
            handle.write("\n")
        return self._path

    def drain(self) -> list[dict[str, Any]]:
        """Read every valid spooled record and rewrite only unreadable lines.

        Parsing happens before the spool file is replaced, so a corrupt line
        never causes already-consumed records to be discarded: malformed lines
        stay in the spool for inspection instead of being silently dropped.

        :returns: parsed records in append order (empty list when nothing spooled).
        """
        if not self._path.exists():
            return []
        text = self._path.read_text(encoding="utf-8")
        records: list[dict[str, Any]] = []
        leftover: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                leftover.append(line)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(
            "\n".join(leftover) + ("\n" if leftover else ""), encoding="utf-8"
        )
        tmp.replace(self._path)
        return records

    def pending(self) -> int:
        """Number of records currently spooled (cheap line count)."""
        if not self._path.exists():
            return 0
        return sum(
            1 for line in self._path.read_text(encoding="utf-8").splitlines() if line.strip()
        )

    def _sanitize(self, event: dict[str, Any]) -> dict[str, Any]:
        """Reduce one event to its safe-at-rest representation."""
        record: dict[str, Any] = {
            key: event[key]
            for key in _METADATA_KEYS
            if key in event and event[key] is not None
        }
        raw = event.get("raw_payload") or event.get("code_or_config")
        if raw is not None:
            text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, sort_keys=True)
            record["payload_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if self._transform is not None:
            record = self._transform(record)
        return record
