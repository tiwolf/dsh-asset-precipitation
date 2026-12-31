"""T6.5 health probes: the Fail-Open switch for the injection path.

``HealthProbe`` runs a set of named synchronous probes and assembles a
:class:`~core.models.HealthReport`. Probe outcomes: exception or ``False``
means ``down``; anything else is ``up``. The report is cached so
:meth:`preflight_degraded` is a cheap attribute read on the hot path —
the contract requires skipping injection within 100 ms of a failure, and
a cached verdict plus an empty response trivially beats that budget.

``StaticProbeSet`` is the deterministic test double: flip services up/down
without real I/O.
"""

from __future__ import annotations

import time
from typing import Callable

from core.interfaces import IHealthProbe, utcnow
from core.models import HealthReport, ServiceHealth

#: Services whose outage must degrade preflight injection.
CRITICAL_SERVICES = ("registry", "snapshot")

ProbeFn = Callable[[], object]


class HealthProbe(IHealthProbe):
    """Named-probe health aggregator with a cached latest report."""

    def __init__(
        self,
        probes: dict[str, ProbeFn] | None = None,
        critical_services: tuple[str, ...] = CRITICAL_SERVICES,
    ) -> None:
        """Create the probe set.

        :param probes: ``service name -> zero-arg callable``; the callable
            returns truthy when healthy.
        :param critical_services: services whose outage degrades preflight.
        """
        self._probes: dict[str, ProbeFn] = dict(probes or {})
        self._critical = critical_services
        self._probed = False
        self._last_report = HealthReport(
            services={}, degraded=False, failures=[], checked_at=utcnow()
        )

    def add_probe(self, name: str, fn: ProbeFn) -> None:
        """Register or replace one probe.

        :param name: service name.
        :param fn: zero-arg health callable.
        """
        self._probes[name] = fn

    def probe(self) -> HealthReport:
        """Run every probe once and cache the report.

        :returns: the fresh :class:`HealthReport` (also stored as latest).
        """
        services: dict[str, ServiceHealth] = {}
        failures: list[str] = []
        started = time.perf_counter()
        for name, fn in self._probes.items():
            try:
                healthy = bool(fn())
            except Exception:
                healthy = False
            services[name] = ServiceHealth.UP if healthy else ServiceHealth.DOWN
            if not healthy:
                failures.append(name)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._probed = True
        self._last_report = HealthReport(
            services=services,
            degraded=bool(failures),
            failures=failures,
            checked_at=utcnow(),
        )
        # Probing itself must never blow the Fail-Open budget silently.
        if elapsed_ms > 500.0:
            self._last_report = self._last_report.model_copy(
                update={"failures": [*failures, "__probe_timeout__"]}
            )
        return self._last_report

    def preflight_degraded(self) -> bool:
        """Cached verdict: should preflight skip injection right now?

        :returns: ``True`` when the latest probe run found any critical
            service down. Before the first probe there is no evidence of
            failure, so injection proceeds (budget guards still apply).
        """
        if not self._probes:
            return False
        if not self._probed:
            # No evidence of failure yet: injection may proceed (the budget
            # guards still apply), so "unknown" is not "degraded" here.
            return False
        # Only *probed* critical services count: a critical service with no
        # probe registered has no evidence either way and must not block.
        return any(
            service is not ServiceHealth.UP
            for name, service in self._last_report.services.items()
            if name in self._critical
        )


class StaticProbeSet(HealthProbe):
    """Deterministic probe double for tests and demos."""

    def __init__(self, states: dict[str, bool] | None = None) -> None:
        """Create probes whose health is read from ``states``.

        :param states: initial ``service name -> healthy`` mapping.
        """
        self._states = dict(states or {})
        super().__init__(
            probes={name: (lambda n=name: self._states.get(n, True)) for name in self._states}
        )

    def set_state(self, name: str, healthy: bool) -> None:
        """Flip one service's simulated health.

        :param name: service name.
        :param healthy: simulated outcome of the probe.
        """
        self._states[name] = healthy