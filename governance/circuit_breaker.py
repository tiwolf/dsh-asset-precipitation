"""T6.3 runtime health patrol + precise failure-attribution circuit breaker.

ARCHITECTURE_CONTRACTS.md §三 error-attribution dictionary governs the
breaker: only ``ERR_TOOL_DEFECT_*`` codes (tool's own syntax/import/output
schema failures) count toward the consecutive-failure chain;
``ERR_CALLER_INPUT_*`` and ``ERR_EXT_DEP_*`` never count (they are recorded
as environment/caller metrics only). When the **same version** fails with a
tool-defect code in **3 consecutive distinct tasks**, the breaker flips the
asset to ``Quarantined`` (retrieval屏蔽 via ``status_factor``) and emits a
``BREAKER_ALERT`` review event.

A success resets the consecutive chain. Quarantine is released only when the
Owner ships a fixed version that passes the T2.4 sandbox smoke
(:meth:`ToolCircuitBreaker.release_quarantine` with a passed
:class:`SmokeTestResult`). Unknown error-code families raise
:class:`~core.errors.ErrorCodeRegistryError` at classification time — the
dictionary must fail loud, never guess.

Store/notifier wiring is optional and Fail-Open: breaker state is
authoritative internally; store updates and alert delivery degrade quietly
so governance bookkeeping never breaks the runtime path.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from core.errors import ErrorCodeRegistryError, ErrorCategory, classify_error
from core.interfaces import IAssetStore, INotifier, utcnow
from core.models import (
    ReviewEvent,
    ReviewEventType,
    SmokeTestResult,
    ToolAsset,
    ToolStatus,
)

#: Contract constant: consecutive distinct tasks before quarantine.
DEFAULT_DISTINCT_TASK_THRESHOLD = 3


@dataclass(frozen=True)
class CircuitBreakerConfig:
    """Breaker tunables (deployment-changeable, contract default 3).

    :param distinct_task_threshold: consecutive distinct failing tasks for
        one version before quarantine.
    """

    distinct_task_threshold: int = DEFAULT_DISTINCT_TASK_THRESHOLD

    def __post_init__(self) -> None:
        if self.distinct_task_threshold < 1:
            raise ValueError(
                "distinct_task_threshold must be >= 1, got "
                f"{self.distinct_task_threshold}"
            )


@dataclass
class _VersionState:
    """Consecutive distinct-task defect tracking of one (tool_id, version)."""

    defect_tasks: list[str] = field(default_factory=list)
    last_error_code: str | None = None
    quarantined: bool = False
    total_defects: int = 0


@dataclass(frozen=True)
class BreakerOutcome:
    """Result of recording one execution failure.

    Attributes:
        counted: whether the failure counted toward the breaker chain
            (only ``ERR_TOOL_DEFECT_*``).
        quarantined: version quarantine state after this record.
        just_quarantined: whether this record tripped the breaker.
        category: resolved :class:`ErrorCategory` of the error code.
        error_code: the input error code.
        defect_tasks: distinct defect task ids in the current chain.
    """

    counted: bool
    quarantined: bool
    just_quarantined: bool
    category: ErrorCategory
    error_code: str
    defect_tasks: tuple[str, ...]


class ToolCircuitBreaker:
    """Precise failure-attribution breaker (T6.3).

    :class:`IAssetStore` and :class:`~core.interfaces.INotifier` wiring is
    optional: without them the breaker still tracks every version's defect
    chain internally and reports quarantine state via
    :meth:`status_of`/:class:`BreakerOutcome`, which is what the governance
    tests and CLI tooling consume.
    """

    def __init__(
        self,
        config: CircuitBreakerConfig | None = None,
        store: IAssetStore | None = None,
        notifier: INotifier | None = None,
    ) -> None:
        """Create the breaker.

        :param config: tunables; defaults implement the contract (3 tasks).
        :param store: optional registry store receiving quarantine status
            updates and defect-metric writes.
        :param notifier: optional review-event sink receiving
            ``BREAKER_ALERT`` events (delivery failures stay internal).
        """
        self._config = config or CircuitBreakerConfig()
        self._states: dict[tuple[str, str], _VersionState] = {}
        self._non_defect_counts: dict[str, int] = defaultdict(int)
        self._store = store
        self._notifier = notifier

    @property
    def config(self) -> CircuitBreakerConfig:
        """The active tunables."""
        return self._config

    def record_failure(
        self, tool_id: str, version: str, task_id: str, error_code: str
    ) -> BreakerOutcome:
        """Record one failed invocation and update the version's chain.

        Only ``ERR_TOOL_DEFECT_*`` codes extend the chain; other families
        are metered into :meth:`non_defect_counts` and never quarantine.
        Repeated failures inside one task count once (distinct-task rule).

        :param tool_id: failing asset id.
        :param version: failing asset version.
        :param task_id: task the failing invocation ran in.
        :param error_code: registered error code of the failure.
        :returns: the :class:`BreakerOutcome` for this record.
        :raises ErrorCodeRegistryError: when ``error_code`` matches no known
            family (contract drift — fail loud).
        """
        spec = classify_error(error_code)  # raises on unknown families
        if not spec.counts_toward_circuit_breaker:
            self._non_defect_counts[spec.category.value] += 1
            state = self._states.get((tool_id, version))
            return BreakerOutcome(
                counted=False,
                quarantined=state is not None and state.quarantined,
                just_quarantined=False,
                category=spec.category,
                error_code=error_code,
                defect_tasks=tuple(state.defect_tasks) if state else (),
            )
        state = self._states.setdefault((tool_id, version), _VersionState())
        state.total_defects += 1
        state.last_error_code = error_code
        if task_id not in state.defect_tasks:
            state.defect_tasks.append(task_id)
        just_quarantined = False
        if not state.quarantined and len(state.defect_tasks) >= (
            self._config.distinct_task_threshold
        ):
            state.quarantined = True
            just_quarantined = True
            self._apply_quarantine(tool_id, version, state, error_code)
        return BreakerOutcome(
            counted=True,
            quarantined=state.quarantined,
            just_quarantined=just_quarantined,
            category=spec.category,
            error_code=error_code,
            defect_tasks=tuple(state.defect_tasks),
        )

    def record_success(self, tool_id: str, version: str) -> None:
        """Reset the consecutive-defect chain after a successful invocation.

        Quarantine is *not* auto-released here: release requires a fixed
        version passing the T2.4 sandbox smoke (:meth:`release_quarantine`).

        :param tool_id: succeeding asset id.
        :param version: succeeding asset version.
        """
        state = self._states.get((tool_id, version))
        if state is not None and not state.quarantined:
            state.defect_tasks.clear()
            state.last_error_code = None
            self._write_defect_metric(tool_id, version, 0)

    def release_quarantine(
        self, tool_id: str, version: str, smoke: SmokeTestResult
    ) -> bool:
        """Release a quarantine when the fixed version passes the T2.4 smoke.

        :param tool_id: quarantined asset id.
        :param version: quarantined asset version.
        :param smoke: sandbox smoke result of the Owner's fix.
        :returns: ``True`` when the quarantine was released (status flips to
            ``Verified`` and the chain clears); ``False`` when nothing was
            quarantined or the smoke did not pass.
        """
        state = self._states.get((tool_id, version))
        if state is None or not state.quarantined or not smoke.passed:
            return False
        state.quarantined = False
        state.defect_tasks.clear()
        state.last_error_code = None
        self._apply_status(tool_id, version, ToolStatus.VERIFIED)
        self._write_defect_metric(tool_id, version, 0)
        return True

    def status_of(self, tool_id: str, version: str) -> ToolStatus | None:
        """Internal breaker view of one version's quarantine state.

        :param tool_id: asset id.
        :param version: asset version.
        :returns: ``ToolStatus.QUARANTINED`` when tripped, ``None`` when
            unknown or not quarantined (the asset's own status may differ).
        """
        state = self._states.get((tool_id, version))
        if state is None or not state.quarantined:
            return None
        return ToolStatus.QUARANTINED

    def non_defect_counts(self) -> dict[str, int]:
        """Per-category meter of never-counted failures (caller/ext-dep)."""
        return dict(self._non_defect_counts)

    def reset(self) -> None:
        """Clear all version chains and meters (replay)."""
        self._states.clear()
        self._non_defect_counts.clear()

    # -- store / notifier wiring (Fail-Open) ----------------------------------

    def _apply_quarantine(
        self, tool_id: str, version: str, state: _VersionState, error_code: str
    ) -> None:
        """Flip the stored asset to Quarantined and alert the Owner."""
        asset = self._find_asset(tool_id, version)
        self._apply_status(tool_id, version, ToolStatus.QUARANTINED)
        self._write_defect_metric(tool_id, version, len(state.defect_tasks))
        if self._notifier is None:
            return
        try:
            event = ReviewEvent(
                event_id=f"rev_{uuid.uuid4().hex}",
                event_type=ReviewEventType.BREAKER_ALERT,
                tool_id=tool_id,
                namespace=asset.namespace if asset is not None else None,
                detail={
                    "version": version,
                    "error_code": error_code,
                    "defect_task_ids": list(state.defect_tasks),
                    "total_defects": state.total_defects,
                    "threshold": self._config.distinct_task_threshold,
                },
                created_at=utcnow(),
            )
            self._notifier.notify(event)
        except Exception:
            # Alert delivery is Fail-Open: the breaker state is already applied.
            pass

    def _apply_status(self, tool_id: str, version: str, status: ToolStatus) -> None:
        """Persist one status flip to the store (store errors stay internal)."""
        asset = self._find_asset(tool_id, version)
        if asset is None or self._store is None:
            return
        try:
            self._store.upsert_asset(asset.model_copy(update={"status": status}))
        except Exception:
            pass

    def _write_defect_metric(
        self, tool_id: str, version: str, value: int
    ) -> None:
        """Mirror ``consecutive_defect_failures`` into the stored asset."""
        asset = self._find_asset(tool_id, version)
        if asset is None or self._store is None:
            return
        try:
            metrics = asset.metrics.model_copy(
                update={"consecutive_defect_failures": value}
            )
            self._store.upsert_asset(
                asset.model_copy(update={"metrics": metrics})
            )
        except Exception:
            pass

    def _find_asset(self, tool_id: str, version: str) -> ToolAsset | None:
        """Locate one stored asset by (tool_id, version); None when unknown."""
        if self._store is None:
            return None
        try:
            for asset in self._store.list_assets():
                if asset.tool_id == tool_id and asset.version == version:
                    return asset
        except Exception:
            return None
        return None


__all__ = [
    "BreakerOutcome",
    "CircuitBreakerConfig",
    "DEFAULT_DISTINCT_TASK_THRESHOLD",
    "ToolCircuitBreaker",
    "ErrorCodeRegistryError",
]