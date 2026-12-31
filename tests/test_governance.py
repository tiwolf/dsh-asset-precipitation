"""Governance tier tests (Session 4, T6.1 RBAC + T6.5 health/spool).

Covers the view/govern permission matrix, the health probe verdicts that
drive Fail-Open injection, and the degraded-event spool's zero-plaintext
guarantee.
"""

from __future__ import annotations

import json

from benchmarks.baseline_stubs import build_tool_asset
from core.models import ToolAsset, ToolStatus, UserRole, Visibility
from governance.health import HealthProbe, StaticProbeSet
from governance.rbac import RoleBasedAccessControl
from governance.spool import DegradedEventSpool

CODE = "def helper(x):\n    return x + 1\n"


def make_asset(
    tool_id: str,
    namespace: str = "team_demo/proj_demo",
    owner: str = "owner_x",
    visibility: Visibility = Visibility.TEAM,
) -> ToolAsset:
    """Build one contract-valid asset with explicit ownership/visibility."""
    return build_tool_asset(
        tool_id=tool_id,
        namespace=namespace,
        name="helper",
        version="0.1.0",
        summary="A helper.",
        code=CODE,
    ).model_copy(
        update={
            "owner_id": owner,
            "visibility": visibility,
            "status": ToolStatus.VERIFIED,
        }
    )


# -- RBAC --------------------------------------------------------------------------


def test_member_sees_only_own_and_namespaced_assets():
    """Members see their own assets plus allow-listed namespaces."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("alice", UserRole.MEMBER, namespaces={"team_a/ns_a"})
    own = make_asset("ast_own", namespace="team_x/ns_x", owner="alice")
    allowed = make_asset("ast_allowed", namespace="team_a/ns_a")
    foreign = make_asset("ast_foreign", namespace="team_b/ns_b")
    assert rbac.can_view("alice", own) is True
    assert rbac.can_view("alice", allowed) is True
    assert rbac.can_view("alice", foreign) is False


def test_private_assets_are_owner_or_maintainer_only():
    """Private visibility bypasses namespace membership for Members."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("alice", UserRole.MEMBER, namespaces={"team_x/ns_x"})
    rbac.register_user("bob", UserRole.MEMBER)  # owner, no namespace grants
    private = make_asset(
        "ast_priv", namespace="team_x/ns_x", owner="bob", visibility=Visibility.PRIVATE
    )
    assert rbac.can_view("alice", private) is False
    assert rbac.can_view("bob", private) is True


def test_maintainer_sees_everything_and_governs():
    """Maintainers bypass namespace checks and hold governance rights."""
    rbac = RoleBasedAccessControl()
    rbac.register_user("root", UserRole.MAINTAINER)
    rbac.register_user("alice", UserRole.MEMBER)
    asset = make_asset("ast_any", namespace="team_c/ns_c", owner="bob")
    assert rbac.can_view("root", asset) is True
    assert rbac.can_govern("root", asset) is True
    assert rbac.can_govern("alice", asset) is False


def test_unknown_users_are_denied_everything():
    """Fail closed on the governance plane: no registration, no access."""
    rbac = RoleBasedAccessControl()
    asset = make_asset("ast_x")
    assert rbac.can_view("stranger", asset) is False
    assert rbac.can_govern("stranger", asset) is False


# -- Health probes ------------------------------------------------------------------


def test_static_probe_set_verdicts():
    """All-up reports healthy; a critical outage degrades preflight."""
    health = StaticProbeSet({"registry": True, "snapshot": True})
    report = health.probe()
    assert report.degraded is False
    assert health.preflight_degraded() is False

    health.set_state("registry", False)
    report = health.probe()
    assert report.degraded is True
    assert "registry" in report.failures
    assert health.preflight_degraded() is True

    health.set_state("registry", True)
    health.probe()
    assert health.preflight_degraded() is False


def test_probe_exception_counts_as_down():
    """A raising probe is a failed probe, never a crash of the caller."""
    def exploding():
        raise RuntimeError("socket timeout")

    health = HealthProbe(probes={"registry": exploding})
    report = health.probe()
    assert report.services["registry"].value == "down"
    assert health.preflight_degraded() is True


def test_unprobed_health_does_not_block_injection():
    """Before the first probe there is no evidence of failure."""
    health = StaticProbeSet({"registry": True})
    assert health.preflight_degraded() is False


def test_noncritical_outage_keeps_injection_alive():
    """Only critical services (registry/snapshot) degrade preflight."""
    health = StaticProbeSet({"registry": True, "analytics": False})
    health.probe()
    assert health.preflight_degraded() is False


# -- Degraded-event spool -------------------------------------------------------------


def test_spool_never_writes_plaintext_secrets(tmp_path):
    """Raw payload content is hashed, never stored, by default."""
    spool = DegradedEventSpool(tmp_path / "spool.jsonl")
    secret = "sk-live-ABCDEF1234567890secret"
    spool.record(
        {
            "event_id": "evt_1",
            "timestamp": "2026-12-29T00:00:00+00:00",
            "task_id": "task_1",
            "user_id": "alice",
            "namespace_hint": "team_a",
            "tool_name": "helper",
            "raw_payload": f"api_key = '{secret}'",
        }
    )
    on_disk = (tmp_path / "spool.jsonl").read_text(encoding="utf-8")
    assert secret not in on_disk
    record = json.loads(on_disk)
    assert record["payload_sha256"]
    assert record["task_id"] == "task_1"


def test_spool_drain_roundtrip_and_pending(tmp_path):
    """Drain returns every record once and empties the file."""
    spool = DegradedEventSpool(tmp_path / "spool.jsonl")
    spool.record({"event_id": "evt_1", "task_id": "t1"})
    spool.record({"event_id": "evt_2", "task_id": "t2"})
    assert spool.pending() == 2
    drained = spool.drain()
    assert [r["event_id"] for r in drained] == ["evt_1", "evt_2"]
    assert spool.pending() == 0
    assert spool.drain() == []


def test_spool_transform_whitelists_redacted_text(tmp_path):
    """A caller-supplied transform may add sanitized content explicitly."""
    spool = DegradedEventSpool(
        tmp_path / "spool.jsonl",
        transform=lambda record: {
            **record,
            "redacted_text": "api_key = '${TOOL_HELPER_API_KEY}'",
        },
    )
    spool.record({"event_id": "evt_1", "raw_payload": "sk-live-SECRET123456"})
    on_disk = (tmp_path / "spool.jsonl").read_text(encoding="utf-8")
    assert "SECRET123456" not in on_disk
    assert "${TOOL_HELPER_API_KEY}" in on_disk