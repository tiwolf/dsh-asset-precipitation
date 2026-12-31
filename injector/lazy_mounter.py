"""On-demand lazy mounting of one selected tool (Session 7, T5.2).

The mounter intercepts the agent's *first* invocation of a tool and materializes
it just in time, in two protocol families:

* **Native Python / CLI** — validate the caller's permission and the
  ``required_env_vars`` authorization, pull the snapshot from the artifact
  store into a fresh isolated directory, verify the declared dependency
  environment, and return an executable handle (P95 < 1 s; the work is file IO
  plus ``importlib.util.find_spec`` probes, no image pulls).
* **MCP tools** — phase 1 (:meth:`LazyMounter.register_schema`) registers only
  the lightweight ``ToolSchema``; phase 2 (:meth:`mount_and_prepare`, triggered
  by the first call) activates a pooled connection (subprocess or remote
  SSE/Streamable-HTTP in deployment; an injectable connector stub here) and
  stamps a lease. Idle connections are recycled after 15 minutes
  (:meth:`LazyMounter.recycle_idle`, also invoked opportunistically on mount).

Every failure path returns the structured degradation handle
``{mount_status: "FAILED", fallback_hint: ...}`` guiding the agent to write the
step itself — :meth:`mount_and_prepare` never raises into the agent loop.
"""

from __future__ import annotations

import importlib.util
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from core.interfaces import ILazyMounter, IRBAC, ISnapshotStore
from core.models import (
    MountHandle,
    MountRequest,
    MountStatus,
    Protocol,
    ToolAsset,
    ToolStatus,
)

#: Default structured fallback guidance (ARCHITECTURE_CONTRACTS.md §二.5).
DEFAULT_FALLBACK_TEMPLATE = (
    "复用工具挂载失败（{reason}），请根据需求直接编写 Python 代码完成该步骤。"
)

_UNSAFE_ID_RE = re.compile(r"[^a-z0-9_]+")
_DEP_SPEC_SPLIT_RE = re.compile(r"[><=!~;\[\s]")


@dataclass
class MountConfig:
    """Deployment-tunable lazy-mount knobs."""

    #: Idle lifetime of a pooled MCP connection before recycling (15 min).
    idle_recycle_sec: float = 900.0
    #: Structured degradation guidance template (``{reason}`` interpolated).
    fallback_template: str = DEFAULT_FALLBACK_TEMPLATE

    def __post_init__(self) -> None:
        """Fail loud on impossible configurations."""
        if self.idle_recycle_sec <= 0:
            raise ValueError(
                f"idle_recycle_sec must be > 0, got {self.idle_recycle_sec}"
            )
        if "{reason}" not in self.fallback_template:
            raise ValueError("fallback_template must contain {reason}")


def _default_env_authorizer(user_id: str, required_env_vars: list[str]) -> bool:
    """Default authorization: every required variable present in the environment.

    :param user_id: requesting user (deployment adapters may map per-user grants).
    :param required_env_vars: variables the asset declares.
    :returns: True when all variables are set.
    """
    return all(name in os.environ for name in required_env_vars)


def _default_connector(asset: ToolAsset) -> str:
    """Default MCP connector stub: a deterministic pseudo connection reference.

    :param asset: the asset to activate.
    :returns: an opaque connection reference string.
    """
    return f"conn://{asset.tool_id}@{asset.version}"


def _dependency_available(dependency: str) -> bool:
    """Check one declared dependency requirement against the local environment.

    :param dependency: a PEP 508-style requirement string (version specifiers
        are ignored; only the distribution root package is probed).
    :returns: True when the root package is importable in this environment.
    """
    root = _DEP_SPEC_SPLIT_RE.split(dependency.strip(), 1)[0]
    if not root:
        return False
    try:
        return importlib.util.find_spec(root) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _version_key(version: str) -> tuple[int, int, int]:
    """Parse ``X.Y.Z`` into a comparable tuple; malformed parts count as 0."""
    parts: list[int] = []
    for chunk in version.split(".")[:3]:
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


@dataclass
class _PooledConn:
    """One pooled MCP connection entry (schema registration + lease)."""

    tool_id: str
    version: str
    #: Connection reference; None until phase 2 activates it.
    conn_ref: str | None
    schema_registered: bool
    last_used: datetime
    lease_expires_at: datetime


@dataclass
class LazyMounter(ILazyMounter):
    """Two-phase on-demand mounter with pooled MCP connections."""

    def __init__(
        self,
        store: object,
        snapshots: ISnapshotStore,
        rbac: IRBAC | None = None,
        env_authorizer: Callable[[str, list[str]], bool] | None = None,
        connector: Callable[[ToolAsset], str] | None = None,
        config: MountConfig | None = None,
    ) -> None:
        """Wire the mounter.

        :param store: asset metadata source exposing ``list_assets()`` (the
            mounter resolves by ``tool_id`` and picks the latest eligible version).
        :param snapshots: ``ISnapshotStore`` providing the artifact bytes.
        :param rbac: optional ``IRBAC``; when set, ``can_view`` gates mounting.
        :param env_authorizer: ``（user_id, required_env_vars) -> bool``;
            defaults to environment presence.
        :param connector: ``asset -> connection reference`` activation stub for
            MCP tools; deployment plugs in subprocess/SSE establishment.
        :param config: idle-recycle and fallback-template tunables.
        """
        self._store = store
        self._snapshots = snapshots
        self._rbac = rbac
        self._env_authorizer = env_authorizer or _default_env_authorizer
        self._connector = connector or _default_connector
        self._config = config or MountConfig()
        self._pool: dict[str, _PooledConn] = {}

    # -- ILazyMounter --------------------------------------------------------------

    def mount_and_prepare(self, request: MountRequest) -> MountHandle:
        """Validate, then materialize or activate one tool. Never raises.

        :param request: first-call mount request (tool id, user, optional version).
        :returns: ``MOUNTED`` handle with ``mount_ref`` (isolated exec dir +
            entrypoint for native/CLI; pooled connection reference for MCP), or
            ``FAILED`` with the structured ``fallback_hint``.
        """
        try:
            asset = self._resolve(request)
        except Exception as exc:  # noqa: BLE001 — Fail-Open by contract
            return self._fail(request.tool_id, None, f"asset store unavailable ({exc})")
        if asset is None:
            return self._fail(request.tool_id, None, "tool asset not found")

        if self._rbac is not None:
            try:
                allowed = bool(self._rbac.can_view(request.user_id, asset))
            except Exception:  # noqa: BLE001 — deny on probe failure
                allowed = False
            if not allowed:
                return self._fail(
                    request.tool_id, asset.version, "user not authorized for this asset"
                )

        required = list(asset.runtime.required_env_vars)
        if required:
            try:
                authorized = bool(self._env_authorizer(request.user_id, required))
            except Exception:  # noqa: BLE001 — deny on probe failure
                authorized = False
            if not authorized:
                return self._fail(
                    request.tool_id,
                    asset.version,
                    "required env vars not authorized: " + ", ".join(required),
                )

        self.recycle_idle()
        try:
            if asset.classification.protocol is Protocol.MCP_TOOL:
                return self._mount_mcp(asset)
            return self._mount_native(asset)
        except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
            return self._fail(
                request.tool_id, asset.version, str(exc) or type(exc).__name__
            )

    # -- MCP two-phase ----------------------------------------------------------------

    def register_schema(self, asset: ToolAsset) -> None:
        """Phase 1: register the lightweight ToolSchema without any connection.

        :param asset: asset whose schema becomes callable-visible at preflight.
        """
        key = f"{asset.tool_id}@{asset.version}"
        now = datetime.now(timezone.utc)
        entry = self._pool.get(key)
        if entry is None or entry.conn_ref is None:
            self._pool[key] = _PooledConn(
                tool_id=asset.tool_id,
                version=asset.version,
                conn_ref=None,
                schema_registered=True,
                last_used=now,
                lease_expires_at=now
                + timedelta(seconds=self._config.idle_recycle_sec),
            )

    def recycle_idle(self, now: datetime | None = None) -> int:
        """Drop pooled entries idle for at least ``idle_recycle_sec``.

        :param now: reference instant; defaults to the current UTC time.
        :returns: number of entries reclaimed.
        """
        now = now or datetime.now(timezone.utc)
        reclaimable = [
            key
            for key, entry in self._pool.items()
            if (now - entry.last_used).total_seconds()
            >= self._config.idle_recycle_sec
        ]
        for key in reclaimable:
            del self._pool[key]
        return len(reclaimable)

    # -- internals ---------------------------------------------------------------------

    def _resolve(self, request: MountRequest) -> ToolAsset | None:
        """Resolve the requested asset (exact version or latest eligible)."""
        matches = [
            asset
            for asset in self._store.list_assets()  # type: ignore[attr-defined]
            if asset.tool_id == request.tool_id
        ]
        if not matches:
            return None
        if request.version is not None:
            for asset in matches:
                if asset.version == request.version:
                    return asset
            # ``list_assets`` only returns the newest row per tool_id, so a
            # pinned predecessor (minor predecessor or a folded major version)
            # must be fetched explicitly through the store's historical lookup.
            getter = getattr(self._store, "get_asset", None)
            if callable(getter):
                latest = matches[0]
                pinned = getter(latest.namespace, latest.name, request.version)
                if pinned is not None and pinned.tool_id == request.tool_id:
                    return pinned
            return None
        eligible = [
            asset
            for asset in matches
            if asset.status
            not in (ToolStatus.QUARANTINED, ToolStatus.DEPRECATED)
        ]
        if not eligible:
            return None
        return max(eligible, key=lambda asset: _version_key(asset.version))

    def _mount_native(self, asset: ToolAsset) -> MountHandle:
        """Pull the snapshot into an isolated directory and verify dependencies."""
        payload = self._snapshots.get_snapshot(asset.artifact.artifact_uri)
        safe_id = _UNSAFE_ID_RE.sub("_", asset.tool_id)
        exec_dir = tempfile.mkdtemp(prefix=f"mount_{safe_id}_")
        entry_name = "tool.py"
        with open(os.path.join(exec_dir, entry_name), "wb") as handle:
            handle.write(payload)
        missing = [
            dep
            for dep in asset.runtime.dependencies
            if not _dependency_available(dep)
        ]
        if missing:
            return self._fail(
                asset.tool_id, asset.version, "missing dependency: " + ", ".join(missing)
            )
        return MountHandle(
            mount_status=MountStatus.MOUNTED,
            tool_id=asset.tool_id,
            version=asset.version,
            mount_ref={
                "exec_dir": exec_dir,
                "entrypoint": entry_name,
                "language": asset.runtime.language,
            },
        )

    def _mount_mcp(self, asset: ToolAsset) -> MountHandle:
        """Phase 2: activate (or reuse) the pooled connection under a lease."""
        now = datetime.now(timezone.utc)
        key = f"{asset.tool_id}@{asset.version}"
        entry = self._pool.get(key)
        if entry is not None and entry.lease_expires_at <= now:
            del self._pool[key]  # lease expired: recycle before re-activation
            entry = None
        if entry is not None and entry.conn_ref is not None:
            entry.last_used = now
            entry.lease_expires_at = now + timedelta(
                seconds=self._config.idle_recycle_sec
            )
        else:
            # Phase 2 activation: schema-only registrations (conn_ref None)
            # and fresh entries both go through the connector here.
            conn_ref = self._connector(asset)
            if entry is None:
                entry = _PooledConn(
                    tool_id=asset.tool_id,
                    version=asset.version,
                    conn_ref=conn_ref,
                    schema_registered=True,
                    last_used=now,
                    lease_expires_at=now
                    + timedelta(seconds=self._config.idle_recycle_sec),
                )
                self._pool[key] = entry
            else:
                entry.conn_ref = conn_ref
                entry.schema_registered = True
                entry.last_used = now
                entry.lease_expires_at = now + timedelta(
                    seconds=self._config.idle_recycle_sec
                )
        return MountHandle(
            mount_status=MountStatus.MOUNTED,
            tool_id=asset.tool_id,
            version=asset.version,
            mount_ref={
                "schema_registered": True,
                "connection": entry.conn_ref,
                "phase": "activated",
            },
            lease_expires_at=entry.lease_expires_at,
        )

    def _fail(self, tool_id: str, version: str | None, reason: str) -> MountHandle:
        """Build the structured degradation handle for any failure path."""
        return MountHandle(
            mount_status=MountStatus.FAILED,
            tool_id=tool_id,
            version=version,
            fallback_hint=self._config.fallback_template.format(reason=reason),
        )