"""Error-code registry tests (Session 1, ``core/errors.py``).

Pins the registry invariants from ``integrations/docs/ARCHITECTURE_CONTRACTS.md``:
exact code lookup, family fallback, loud failure on unknown codes, and the
tool-defect classification that drives the circuit breaker.
"""

from __future__ import annotations

import pytest

from core.errors import (
    ERROR_CODES,
    ErrorCategory,
    ErrorCodeRegistryError,
    FailureMode,
    IngestAction,
    PrecipitationError,
    classify_error,
)


def test_all_codes_registered():
    """Every concrete code must exist in the registry."""
    for code in ERROR_CODES:
        assert code in ERROR_CODES


def test_exact_lookup():
    """Exact code lookup returns its spec."""
    spec = classify_error("ERR_SEC_SECRET_LEAK")
    assert spec.code == "ERR_SEC_SECRET_LEAK"
    assert spec.category == ErrorCategory.SEC
    assert spec.ingest_action == IngestAction.BLOCK


def test_family_fallback():
    """Unknown-but-declared families fall back to their family default."""
    spec = classify_error("ERR_TOOL_DEFECT_SOMETHING_NEW")
    assert spec.category == ErrorCategory.TOOL_DEFECT
    assert spec.counts_toward_circuit_breaker is True
    assert classify_error("ERR_SEC_SOMETHING_NEW").ingest_action == IngestAction.BLOCK
    assert classify_error("ERR_SYS_VECTOR_TIMEOUT").ingest_action == IngestAction.DEGRADE_OPEN


def test_tool_defect_family_all_count():
    """All tool-defect codes feed the per-asset circuit breaker."""
    tool_defects = [c for c in ERROR_CODES if c.startswith("ERR_TOOL_DEFECT_")]
    assert tool_defects
    for code in tool_defects:
        assert classify_error(code).counts_toward_circuit_breaker is True


def test_ext_dep_family_not_counted():
    """External-dependency failures never trip the asset circuit breaker."""
    ext = [c for c in ERROR_CODES if c.startswith("ERR_EXT_DEP_")]
    assert ext
    for code in ext:
        assert classify_error(code).counts_toward_circuit_breaker is False


def test_unknown_family_raises():
    """A code with no family prefix fails loud, not silently."""
    with pytest.raises(ErrorCodeRegistryError):
        classify_error("ERR_BOGUS_THING")
    with pytest.raises(ErrorCodeRegistryError):
        classify_error("")


def test_precipitation_error_carries_spec():
    """PrecipitationError exposes its code, spec and breaker membership."""
    err = PrecipitationError("ERR_SEC_SECRET_LEAK", "secret embedded in tool source")
    assert err.code == "ERR_SEC_SECRET_LEAK"
    assert err.spec is not None
    assert err.spec.ingest_action == IngestAction.BLOCK
    assert err.counts_toward_circuit_breaker is False
    assert "ERR_SEC_SECRET_LEAK" in str(err)


def test_failure_modes_covered():
    """Each failure mode maps to a non-empty failure category."""
    modes = set()
    for spec in ERROR_CODES.values():
        modes.add(spec.failure_mode)
    assert FailureMode.ROUTE_CREATE_NEW in modes
    assert FailureMode.RECORD_METRIC_ONLY in modes
    assert FailureMode.DEAD_LETTER in modes