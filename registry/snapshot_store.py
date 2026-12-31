"""T4.2 versioned artifact snapshot storage: local directory and S3-compatible.

Snapshots are immutable ``(tool_id, version)`` payloads referenced by
``ToolAsset.artifact.artifact_uri``. URIs are content-free opaque handles:
``local://snapshots/<tool_id>/<version>`` or ``s3://<bucket>/<prefix>/...``.

Fail-close rule (GOAL.md red line): a snapshot backend that cannot be
reached raises :class:`PrecipitationError` — callers must never mistake an
unreachable mount for an empty one. The S3 backend requires ``boto3`` and
fails loud at construction when it is missing (``ERR_MOUNT_SOURCE_UNAVAILABLE``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from core.errors import PrecipitationError
from core.interfaces import ISnapshotStore


class _S3ClientLike(Protocol):
    """Minimal surface :class:`S3SnapshotStore` uses from boto3."""

    def put_object(self, **kwargs: Any) -> Any: ...

    def get_object(self, **kwargs: Any) -> Any: ...


class LocalSnapshotStore(ISnapshotStore):
    """Filesystem snapshot backend (development and benchmark default)."""

    SCHEME = "local"

    def __init__(self, root_dir: str | Path) -> None:
        """Create the store rooted at ``root_dir`` (created on demand).

        :param root_dir: directory that holds ``<tool_id>/<version>`` files.
        """
        self._root = Path(root_dir)
        self._root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def uri_for(tool_id: str, version: str) -> str:
        """Canonical artifact URI for one snapshot version."""
        return f"local://snapshots/{tool_id}/{version}"

    def _path_for(self, tool_id: str, version: str) -> Path:
        """Resolve the snapshot file path, refusing path-escaping ids."""
        if "/" in tool_id or "\\" in tool_id or ".." in (tool_id, version):
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"unsafe snapshot id components: {tool_id!r}/{version!r}",
            )
        return self._root / tool_id / f"{version}.bin"

    def put_snapshot(self, tool_id: str, version: str, payload: bytes) -> str:
        """Persist one immutable snapshot and return its artifact URI.

        :param tool_id: asset id (no path separators).
        :param version: semver string.
        :param payload: raw artifact bytes.
        :returns: ``local://snapshots/<tool_id>/<version>``.
        """
        path = self._path_for(tool_id, version)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return self.uri_for(tool_id, version)

    def get_snapshot(self, artifact_uri: str) -> bytes:
        """Read one snapshot by its artifact URI.

        :param artifact_uri: URI produced by :meth:`put_snapshot` (or any
            ``local://snapshots/...`` URI).
        :returns: the raw payload bytes.
        :raises PrecipitationError: ``ERR_CALLER_INPUT_INVALID_ARG`` for
            foreign schemes or malformed URIs, ``ERR_SYS_STORAGE_DOWN`` for
            a missing file.
        """
        prefix = f"{self.SCHEME}://snapshots/"
        if not artifact_uri.startswith(prefix):
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"not a local snapshot URI: {artifact_uri!r}",
            )
        rest = artifact_uri[len(prefix) :]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"malformed snapshot URI: {artifact_uri!r}",
            )
        tool_id, version = parts[0], parts[1][: -len(".bin")] if parts[1].endswith(".bin") else parts[1]
        path = self._path_for(tool_id, version)
        if not path.exists():
            raise PrecipitationError(
                "ERR_SYS_STORAGE_DOWN", f"snapshot missing: {artifact_uri!r}"
            )
        return path.read_bytes()


class S3SnapshotStore(ISnapshotStore):
    """S3-compatible snapshot backend (production target, Session 4 skeleton).

    Requires ``boto3``; construction fails loud with
    ``ERR_MOUNT_SOURCE_UNAVAILABLE`` when the driver is absent or no client
    factory is supplied. The object layout mirrors the local backend:
    ``s3://<bucket>/<prefix>/<tool_id>/<version>.bin``.
    """

    SCHEME = "s3"

    def __init__(
        self,
        bucket: str,
        prefix: str = "snapshots",
        client: _S3ClientLike | None = None,
    ) -> None:
        """Resolve the boto3 client eagerly (fail loud, never lazy-silent).

        :param bucket: target bucket name.
        :param prefix: key prefix inside the bucket.
        :param client: optional pre-built client (tests inject fakes); a
            default ``boto3.client("s3")`` is built when omitted.
        :raises PrecipitationError: ``ERR_MOUNT_SOURCE_UNAVAILABLE`` when no
            client can be resolved.
        """
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        if client is not None:
            self._client = client
            return
        try:
            import boto3
        except ImportError as exc:
            raise PrecipitationError(
                "ERR_MOUNT_SOURCE_UNAVAILABLE",
                f"boto3 unavailable for S3 snapshot store: {exc}",
            ) from exc
        self._client = boto3.client("s3")

    def _key(self, tool_id: str, version: str) -> str:
        """Object key for one snapshot version."""
        return f"{self._prefix}/{tool_id}/{version}.bin"

    def put_snapshot(self, tool_id: str, version: str, payload: bytes) -> str:
        """Upload one snapshot and return its ``s3://`` artifact URI.

        :param tool_id: asset id.
        :param version: semver string.
        :param payload: raw artifact bytes.
        :returns: ``s3://<bucket>/<prefix>/<tool_id>/<version>.bin``.
        """
        self._client.put_object(
            Bucket=self._bucket, Key=self._key(tool_id, version), Body=payload
        )
        return f"s3://{self._bucket}/{self._key(tool_id, version)}"

    def get_snapshot(self, artifact_uri: str) -> bytes:
        """Download one snapshot by its ``s3://`` URI.

        :param artifact_uri: URI produced by :meth:`put_snapshot`.
        :returns: raw payload bytes.
        :raises PrecipitationError: ``ERR_MODEL_SCHEMA_INVALID`` for foreign
            schemes, ``ERR_SYS_STORAGE_DOWN`` when the object is absent.
        """
        prefix = f"{self.SCHEME}://{self._bucket}/"
        if not artifact_uri.startswith(prefix):
            raise PrecipitationError(
                "ERR_CALLER_INPUT_INVALID_ARG",
                f"not an S3 snapshot URI for this bucket: {artifact_uri!r}",
            )
        key = artifact_uri[len(prefix) :]
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise PrecipitationError(
                "ERR_SYS_STORAGE_DOWN",
                f"S3 get failed for {artifact_uri!r}: {exc}",
            ) from exc
        body = response["Body"]
        data = body.read()
        close = getattr(body, "close", None)
        if callable(close):
            close()
        return data
