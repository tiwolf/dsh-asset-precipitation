"""T6.4 SemVer evolution + smooth retirement (idle/low-success deprecation).

Two independent governance pieces live here:

1. **Contract diff → SemVer bump** (:func:`diff_contracts`,
   :class:`SemverUpgradePlanner`). The diff analyzer compares an old
   :class:`~core.models.ToolContract` against a new one and maps the result
   onto SemVer rules from ARCHITECTURE_CONTRACTS.md:

   - only internal logic / description-level changes → ``Patch``;
   - added **optional** input parameters (or added output properties) →
     ``Minor``;
   - removed parameters, required-ness flips, parameter/output type changes,
     or added **required** input parameters → ``Major``. A Major bump
     *folds the old version*: the predecessor's status flips to
     ``Deprecated`` so retrieval stops surfacing it (the contract's fold
     semantic — only explicit version calls reach it).

2. **Idempotent paged patrol** (:class:`LifecyclePatrol`). Periodically
   flips *active* versions (``Verified``/``Recommended``) to ``Deprecated``
   when either retirement signal fires:

   - **zero calls for 90 consecutive days** — no invocation since the last
     activity timestamp (``metrics.last_used_at``, falling back to
     ``audit_meta.updated_at`` / ``created_at`` when never called);
   - **success rate < 60% over the most recent 20 invocations** — the patrol
     keeps a rolling per-version outcome window fed by
     :meth:`LifecyclePatrol.record_invocation`.

   The patrol only touches active versions: ``Draft`` assets have not been
   surfaced yet (zero calls is expected, not a defect signal),
   ``Quarantined`` assets are owned by the T6.3 breaker, and re-running the
   patrol is a no-op on already-``Deprecated`` assets (idempotent).
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from core.interfaces import IAssetStore, utcnow
from core.models import ToolAsset, ToolContract, ToolStatus

#: Contract constants (ARCHITECTURE_CONTRACTS.md §1 / T6.4).
IDLE_DEPRECATION_DAYS = 90
RECENT_WINDOW_SIZE = 20
RECENT_SUCCESS_RATE_FLOOR = 0.6

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

#: Statuses the patrol may retire (active, surfaced versions only).
_PATROLLED_STATUSES = frozenset({ToolStatus.VERIFIED, ToolStatus.RECOMMENDED})


class BumpType:
    """SemVer bump levels ordered by severity (patch < minor < major)."""

    PATCH = "patch"
    MINOR = "minor"
    MAJOR = "major"

    _ORDER = {PATCH: 0, MINOR: 1, MAJOR: 2}

    @classmethod
    def rank(cls, bump: str) -> int:
        """Return the severity rank of a bump level (0=patch … 2=major)."""
        return cls._ORDER[bump]


@dataclass(frozen=True)
class ContractDiff:
    """Structured result of comparing two tool contracts.

    Attributes:
        bump: the SemVer level the diff mandates (``patch``/``minor``/``major``).
        breaking_changes: human-readable breaking findings (any entry forces
            ``major``).
        additive_changes: human-readable backward-compatible findings.
    """

    bump: str
    breaking_changes: tuple[str, ...] = ()
    additive_changes: tuple[str, ...] = ()

    @property
    def is_breaking(self) -> bool:
        """True when the diff mandates a major bump."""
        return self.bump == BumpType.MAJOR


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse ``X.Y.Z`` into its integer components.

    :param version: semver string, e.g. ``"1.4.0"``.
    :returns: the ``(major, minor, patch)`` tuple.
    :raises ValueError: when the string is not ``X.Y.Z``.
    """
    match = _SEMVER_RE.match(version)
    if match is None:
        raise ValueError(f"version must be semver X.Y.Z, got {version!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def bump_version(version: str, bump: str) -> str:
    """Compute the successor version string for one bump level.

    :param version: current semver string.
    :param bump: one of :class:`BumpType` levels.
    :returns: the incremented version string (major/minor reset lower parts).
    :raises ValueError: when either input is invalid.
    """
    major, minor, patch = parse_semver(version)
    if bump == BumpType.MAJOR:
        return f"{major + 1}.0.0"
    if bump == BumpType.MINOR:
        return f"{major}.{minor + 1}.0"
    if bump == BumpType.PATCH:
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"unknown bump level {bump!r}")


def _property_type(schema: dict, name: str) -> object:
    """The comparable type declaration of one property (``type`` key or dict)."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return None
    entry = properties.get(name)
    if isinstance(entry, dict):
        return entry.get("type", entry)
    return entry


def _required_set(schema: dict) -> set[str]:
    """The required-name set of one JSON-schema fragment."""
    required = schema.get("required")
    return set(required) if isinstance(required, list) else set()


def _diff_property_map(
    old_schema: dict, new_schema: dict, label: str, allow_required_additive: bool
) -> tuple[list[str], list[str]]:
    """Compare two schemas' properties; return ``(breaking, additive)`` lists.

    :param old_schema: previous JSON-schema fragment.
    :param new_schema: candidate JSON-schema fragment.
    :param label: ``"input"`` or ``"output"`` (used in findings text).
    :param allow_required_additive: when True, added properties count as
        additive even when required (output plane — consumers ignore unknown
        fields); when False, required additions are breaking (input plane —
        existing callers cannot satisfy them).
    """
    breaking: list[str] = []
    additive: list[str] = []
    old_props = old_schema.get("properties") or {}
    new_props = new_schema.get("properties") or {}
    old_required = _required_set(old_schema)
    new_required = _required_set(new_schema)
    for name in sorted(set(old_props) | set(new_props)):
        in_old, in_new = name in old_props, name in new_props
        if in_old and not in_new:
            breaking.append(f"{label} parameter removed: {name}")
            continue
        if in_new and not in_old:
            if name in new_required and not allow_required_additive:
                breaking.append(f"{label} required parameter added: {name}")
            else:
                kind = "optional " if name not in new_required else ""
                additive.append(f"{label} {kind}parameter added: {name}")
            continue
        old_type = _property_type(old_schema, name)
        new_type = _property_type(new_schema, name)
        if old_type != new_type:
            breaking.append(
                f"{label} parameter type changed: {name} "
                f"({old_type!r} -> {new_type!r})"
            )
        was_required, is_required = name in old_required, name in new_required
        if was_required != is_required:
            breaking.append(
                f"{label} parameter required-ness changed: {name} "
                f"({'required' if was_required else 'optional'} -> "
                f"{'required' if is_required else 'optional'})"
            )
    return breaking, additive


def diff_contracts(old: ToolContract, new: ToolContract) -> ContractDiff:
    """Map a contract change onto its mandated SemVer bump.

    Comparison rules (ARCHITECTURE_CONTRACTS.md §1 lifecycle):

    - input plane: removed parameters, required-ness flips, type changes and
      added **required** parameters are breaking; added optional parameters
      are additive;
    - output plane: removed properties, type changes and required-ness flips
      are breaking; added properties are additive (backward-compatible);
    - summary/description-only drift is non-structural.

    :param old: the predecessor contract.
    :param new: the candidate contract.
    :returns: the :class:`ContractDiff` (``bump`` is ``major`` when any
        breaking finding exists, else ``minor`` when any additive finding
        exists, else ``patch``).
    """
    in_breaking, in_additive = _diff_property_map(
        old.input_schema, new.input_schema, "input", allow_required_additive=False
    )
    out_breaking, out_additive = _diff_property_map(
        old.output_schema, new.output_schema, "output", allow_required_additive=True
    )
    additive = [*in_additive, *out_additive]
    breaking = [*in_breaking, *out_breaking]
    if breaking:
        bump = BumpType.MAJOR
    elif additive:
        bump = BumpType.MINOR
    else:
        bump = BumpType.PATCH
    return ContractDiff(
        bump=bump,
        breaking_changes=tuple(breaking),
        additive_changes=tuple(additive),
    )


@dataclass(frozen=True)
class UpgradePlan:
    """The version plan for upgrading one asset to a new contract.

    Attributes:
        tool_id: the asset family being upgraded.
        old_version: predecessor version string.
        new_version: successor version string.
        bump: the mandated :class:`BumpType` level.
        diff: the structured contract diff behind the bump.
        folds_old: whether the predecessor must be folded (major bumps do).
    """

    tool_id: str
    old_version: str
    new_version: str
    bump: str
    diff: ContractDiff
    folds_old: bool


def plan_upgrade(old_asset: ToolAsset, new_contract: ToolContract) -> UpgradePlan:
    """Compute the SemVer upgrade plan from an old asset to a new contract.

    Pure computation — no store access; use :meth:`SemverUpgradePlanner.commit_upgrade`
    to persist.

    :param old_asset: the predecessor asset (version + contract are inputs).
    :param new_contract: the candidate contract.
    :returns: the :class:`UpgradePlan` (major plans carry ``folds_old=True``).
    """
    diff = diff_contracts(old_asset.contract, new_contract)
    return UpgradePlan(
        tool_id=old_asset.tool_id,
        old_version=old_asset.version,
        new_version=bump_version(old_asset.version, diff.bump),
        bump=diff.bump,
        diff=diff,
        folds_old=diff.bump == BumpType.MAJOR,
    )


class SemverUpgradePlanner:
    """Persists contract upgrades: version bump + old-version folding.

    The planner corrects the upgraded asset's version/parent linkage from
    the computed diff (the caller supplies the new contract and artifact
    metadata, never the version), upserts both versions, and folds the
    predecessor when the bump is major.
    """

    def __init__(self, store: IAssetStore) -> None:
        """Create the planner.

        :param store: asset registry receiving the upgraded and folded assets.
        """
        self._store = store

    def plan_upgrade(
        self, old_asset: ToolAsset, new_contract: ToolContract
    ) -> UpgradePlan:
        """Compute (without persisting) the upgrade plan.

        :param old_asset: predecessor asset.
        :param new_contract: candidate contract.
        :returns: the :class:`UpgradePlan`.
        """
        return plan_upgrade(old_asset, new_contract)

    def commit_upgrade(
        self, old_asset: ToolAsset, upgraded: ToolAsset
    ) -> UpgradePlan:
        """Persist one contract upgrade with its computed version linkage.

        ``upgraded`` must carry the same ``tool_id`` as ``old_asset`` and the
        new contract/artifact; its version field is ignored — the plan's
        computed version wins, and ``parent_version`` is linked to the
        predecessor. The upgraded asset enters as ``Draft`` (a new version
        awaits its own smoke run); on major bumps the predecessor is folded
        to ``Deprecated`` so retrieval stops surfacing it.

        :param old_asset: the predecessor asset currently in the store.
        :param upgraded: the new asset skeleton (same tool_id, new contract).
        :returns: the :class:`UpgradePlan` that was committed.
        :raises ValueError: when ``upgraded.tool_id`` differs from
            ``old_asset.tool_id`` (upgrades never cross tool families).
        """
        if upgraded.tool_id != old_asset.tool_id:
            raise ValueError(
                "upgrade crossed tool families: "
                f"{old_asset.tool_id!r} -> {upgraded.tool_id!r}"
            )
        plan = plan_upgrade(old_asset, upgraded.contract)
        committed = upgraded.model_copy(
            update={
                "version": plan.new_version,
                "parent_version": old_asset.version,
                "status": ToolStatus.DRAFT,
            }
        )
        self._store.upsert_asset(committed)
        if plan.folds_old:
            self._store.upsert_asset(
                old_asset.model_copy(update={"status": ToolStatus.DEPRECATED})
            )
        return plan


@dataclass(frozen=True)
class PatrolReport:
    """Result of one idempotent patrol sweep.

    Attributes:
        scanned: assets examined.
        deprecated: ``(tool_id, version, reason)`` triples actually flipped
            this run (empty on re-runs — idempotent).
        now: the patrol clock reading.
    """

    scanned: int
    deprecated: tuple[tuple[str, str, str], ...] = ()
    now: datetime | None = None


@dataclass
class LifecyclePatrol:
    """Idempent paged retirement patrol (T6.4).

    Retirement signals per active version:

    - zero calls for :data:`IDLE_DEPRECATION_DAYS` consecutive days (measured
      from ``metrics.last_used_at``, falling back to ``audit_meta.updated_at``
      then ``created_at`` when never invoked);
    - success rate below :data:`RECENT_SUCCESS_RATE_FLOOR` over the most
      recent :data:`RECENT_WINDOW_SIZE` recorded invocations (rolling window
      fed by :meth:`record_invocation`).
    """

    store: IAssetStore
    now_fn: Callable[[], datetime] = utcnow
    idle_days: int = IDLE_DEPRECATION_DAYS
    window_size: int = RECENT_WINDOW_SIZE
    success_floor: float = RECENT_SUCCESS_RATE_FLOOR
    _recent: dict[tuple[str, str], deque[bool]] = field(
        default_factory=dict, repr=False
    )

    def record_invocation(self, tool_id: str, version: str, success: bool) -> None:
        """Feed one invocation outcome into the version's rolling window.

        :param tool_id: invoked asset id.
        :param version: invoked asset version.
        :param success: whether the invocation succeeded.
        """
        key = (tool_id, version)
        window = self._recent.get(key)
        if window is None:
            window = deque(maxlen=self.window_size)
            self._recent[key] = window
        window.append(success)

    def success_rate(self, tool_id: str, version: str) -> float | None:
        """Success rate over the recorded window (``None`` when unobserved).

        :param tool_id: asset id.
        :param version: asset version.
        :returns: successes/observations in the rolling window, or ``None``
            when no invocation was recorded for the version.
        """
        window = self._recent.get((tool_id, version))
        if not window:
            return None
        return sum(1 for ok in window if ok) / len(window)

    def patrol(self) -> PatrolReport:
        """Run one idempotent sweep over all stored assets.

        :returns: the :class:`PatrolReport` — ``deprecated`` lists only the
            assets flipped *this* run; a re-run with unchanged inputs flips
            nothing (already-``Deprecated`` assets are skipped).
        """
        now = self.now_fn()
        cutoff = now - timedelta(days=self.idle_days)
        assets = list(self.store.list_assets())
        flipped: list[tuple[str, str, str]] = []
        for asset in assets:
            if asset.status not in _PATROLLED_STATUSES:
                continue
            reason = self._retirement_reason(asset, now, cutoff)
            if reason is None:
                continue
            self.store.upsert_asset(
                asset.model_copy(update={"status": ToolStatus.DEPRECATED})
            )
            flipped.append((asset.tool_id, asset.version, reason))
        return PatrolReport(
            scanned=len(assets), deprecated=tuple(flipped), now=now
        )

    def _retirement_reason(
        self, asset: ToolAsset, now: datetime, cutoff: datetime
    ) -> str | None:
        """Why this asset must be retired now (``None`` when it stays active).

        :param asset: candidate asset (status already filtered active).
        :param now: current patrol clock reading.
        :param cutoff: ``now - idle_days``; activity before it is idle.
        :returns: ``"idle_90d"`` or ``"low_success_rate"`` when retired.
        """
        rate = self.success_rate(asset.tool_id, asset.version)
        if rate is not None and rate < self.success_floor:
            return "low_success_rate"
        last_activity = (
            asset.metrics.last_used_at
            or asset.audit_meta.updated_at
            or asset.audit_meta.created_at
        )
        if last_activity is not None and last_activity < cutoff:
            return "idle_90d"
        return None