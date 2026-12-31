"""Interface-contract tests (Session 1, ``core/interfaces.py``).

Abstract protocols must not be instantiable directly and the ``core``
package must re-export the full Session 1 surface.
"""

from __future__ import annotations

import pytest

import core
from core.interfaces import (
    IAssetStore,
    IAuditSink,
    IDeduplicator,
    IEmbeddingProvider,
    IHealthProbe,
    ILazyMounter,
    ILlmJudge,
    INotifier,
    IPreflightInjector,
    IRBAC,
    ISanitizationGate,
    ISnapshotStore,
    ITraceInterceptor,
    utcnow,
)


def test_abstract_protocols_not_instantiable():
    """ABCs without implementation must refuse direct instantiation."""
    for cls in (
        ITraceInterceptor,
        ISanitizationGate,
        IDeduplicator,
        IPreflightInjector,
        ILazyMounter,
        IAssetStore,
        ISnapshotStore,
        IEmbeddingProvider,
        ILlmJudge,
        IRBAC,
        IHealthProbe,
        IAuditSink,
        INotifier,
    ):
        with pytest.raises(TypeError):
            cls()  # type: ignore[abstract]


def test_subclass_can_instantiate():
    """A concrete subclass implementing the protocol instantiates fine."""
    from core.models import HealthReport

    class Probe(IHealthProbe):
        def probe(self) -> HealthReport:
            return HealthReport(checked_at=utcnow())

        def preflight_degraded(self) -> bool:
            return False

    report = Probe().probe()
    assert report.degraded is False
    assert Probe().preflight_degraded() is False


def test_core_reexports():
    """``core`` exposes the documented Session 1 surface."""
    expected = {
        "ToolAsset",
        "PrecipitationEvent",
        "PreflightResponse",
        "AuditRecord",
        "ToolStatus",
        "Visibility",
        "DedupAction",
        "SanitizeStatus",
        "ErrorCodeRegistryError",
        "PrecipitationError",
        "classify_error",
        "ERROR_CODES",
    }
    assert expected.issubset(set(core.__all__))
    for name in core.__all__:
        assert hasattr(core, name), f"core.{name} missing"


def test_utcnow_is_tz_aware():
    """utcnow returns an aware UTC datetime."""
    now = utcnow()
    assert now.tzinfo is not None
    assert now.utcoffset().total_seconds() == 0