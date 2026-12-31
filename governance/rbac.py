"""T6.1 RBAC: Member/Maintainer roles, namespace isolation, org-change custody.

Visibility semantics (ARCHITECTURE_CONTRACTS.md §二.6):

- ``private`` assets are visible to their owner and to Maintainers only.
- ``team`` / ``org`` assets require the viewer's registered namespace list
  to contain the asset namespace (Maintainers bypass the check).
- Governance (promotion, quarantine, deprecation) requires ``Maintainer``.
- Unknown users are denied everything — fail closed on the governance plane
  (this is the read-permission plane; the Fail-Open rule governs the task
  path, not access control).

Organization-change custody (T6.1 full): when a member leaves a project/
team or is off-boarded entirely, every ``team``/``org``-visible asset they
created stays in its namespace and maintenance transfers to the namespace
``maintainer_group`` — assets are never lost with the person.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from core.interfaces import IRBAC
from core.models import ToolAsset, UserRole, Visibility


@dataclass
class UserRecord:
    """One registered user: role plus the namespaces they may see."""

    role: UserRole
    namespaces: set[str] = field(default_factory=set)


@dataclass
class OrgChangeReport:
    """Result of one organization-change sync."""

    user_id: str
    change: str
    transferred: list[str] = field(default_factory=list)
    """tool_ids of assets whose custody moved to the maintainer_group."""
    affected_namespaces: list[str] = field(default_factory=list)
    """Namespaces the asset-owner linkage was rebuilt for."""
    updated_assets: list[ToolAsset] = field(default_factory=list)
    """Assets whose owner moved to their namespace maintainer group."""


class RoleBasedAccessControl(IRBAC):
    """In-memory RBAC table (T6.1 baseline; directory-backed later)."""

    def __init__(self, users: dict[str, UserRecord] | None = None) -> None:
        """Create the access-control table.

        :param users: initial ``user_id -> UserRecord`` mapping.
        """
        self._users: dict[str, UserRecord] = dict(users or {})
        self._revision = 0

    @property
    def revision(self) -> int:
        """Monotonic counter incremented on every access-table mutation."""
        return self._revision

    def register_user(
        self,
        user_id: str,
        role: UserRole = UserRole.MEMBER,
        namespaces: set[str] | list[str] | None = None,
    ) -> None:
        """Register or replace one user.

        :param user_id: unique user id.
        :param role: ``Member`` or ``Maintainer``.
        :param namespaces: namespace allow-list (empty = nothing visible
            beyond own private assets).
        """
        self._users[user_id] = UserRecord(
            role=role, namespaces=set(namespaces or ())
        )
        self._revision += 1

    def _user(self, user_id: str) -> UserRecord | None:
        """Look up a registered user (``None`` when unknown)."""
        return self._users.get(user_id)

    def role_of(self, user_id: str) -> UserRole | None:
        """The registered role of one user (``None`` when unknown).

        Read plane for dashboard visibility decisions: Maintainers see every
        namespace; Members see only their registered namespaces.
        """
        user = self._users.get(user_id)
        return user.role if user is not None else None

    def namespaces_of(self, user_id: str) -> set[str]:
        """The registered namespace allow-list of one user.

        Empty set for unknown users (fail closed on the read plane).
        """
        user = self._users.get(user_id)
        return set(user.namespaces) if user is not None else set()

    # -- IRBAC -------------------------------------------------------------------

    def can_view(self, user_id: str, asset: ToolAsset) -> bool:
        """Whether one user may see one asset.

        :param user_id: requesting user.
        :param asset: target asset.
        :returns: ``True`` for owners and Maintainers; otherwise namespace
            membership per visibility. Unknown users are always denied.
        """
        user = self._user(user_id)
        if user is None:
            return False
        if user.role is UserRole.MAINTAINER:
            return True
        if asset.owner_id == user_id:
            return True
        if asset.visibility is Visibility.PRIVATE:
            return False
        return asset.namespace in user.namespaces

    def can_govern(self, user_id: str, asset: ToolAsset) -> bool:
        """Whether one user may govern (promote/quarantine) one asset.

        :param user_id: requesting user.
        :param asset: target asset.
        :returns: ``True`` only for registered Maintainers.
        """
        user = self._user(user_id)
        return user is not None and user.role is UserRole.MAINTAINER

    # -- T6.1 full: organization-change custody ---------------------------------

    def sync_member_removed(
        self,
        user_id: str,
        namespace: str,
        assets: list[ToolAsset],
        maintainers: set[str] | None = None,
    ) -> OrgChangeReport:
        """Apply an org change: member left ``namespace``.

        Every ``team``/``org``-visible asset owned by ``user_id`` stays in
        its namespace; maintenance authority moves to the namespace
        ``maintainer_group`` (kept on each asset) and the removed member
        loses all governance rights. ``private`` assets are reported as
        retained-by-owner — off-boarding never deletes or rewrites them.

        :param user_id: the departing member.
        :param namespace: namespace the member was removed from.
        :param assets: candidate assets to scan (the store's full listing is
            the normal input; filtering happens here).
        :param maintainers: current Maintainer ids of the namespace; when
            given, removed maintainers are demoted to Member so custody
            lands on remaining maintainers only.
        :returns: :class:`OrgChangeReport` with transferred tool_ids and
            affected namespaces.
        """
        report = OrgChangeReport(user_id=user_id, change="member_removed")
        updated: list[ToolAsset] = []
        for asset in assets:
            if asset.owner_id != user_id or asset.namespace != namespace:
                continue
            if asset.visibility in (Visibility.TEAM, Visibility.ORG):
                report.transferred.append(asset.tool_id)
                if asset.namespace not in report.affected_namespaces:
                    report.affected_namespaces.append(asset.namespace)
                transferred = asset.model_copy(
                    update={"owner_id": asset.maintainer_group}
                )
                updated.append(transferred)
        record = self._user(user_id)
        if record is not None:
            remaining_namespaces = set(record.namespaces)
            remaining_namespaces.discard(namespace)
            # Membership survives in other namespaces; the removed project is
            # stripped and any governance role is demoted to Member.
            self._users[user_id] = UserRecord(
                role=UserRole.MEMBER, namespaces=remaining_namespaces
            )
        self._revision += 1
        report.updated_assets = updated
        return report

    def sync_member_offboarded(
        self,
        user_id: str,
        assets: list[ToolAsset],
        maintainers: set[str] | None = None,
    ) -> OrgChangeReport:
        """Apply an org change: member fully off-boarded.

        Same custody transfer as :meth:`sync_member_removed` but across
        every namespace the member owned assets in.

        :param user_id: the off-boarded member.
        :param assets: candidate assets to scan.
        :param maintainers: unused for off-boarding (kept for call-site
            symmetry); the member is removed from the RBAC table outright.
        :returns: :class:`OrgChangeReport` aggregating all namespaces.
        """
        report = OrgChangeReport(user_id=user_id, change="member_offboarded")
        updated: list[ToolAsset] = []
        for asset in assets:
            if asset.owner_id != user_id:
                continue
            if asset.visibility in (Visibility.TEAM, Visibility.ORG):
                report.transferred.append(asset.tool_id)
                if asset.namespace not in report.affected_namespaces:
                    report.affected_namespaces.append(asset.namespace)
                updated.append(
                    asset.model_copy(update={"owner_id": asset.maintainer_group})
                )
        self._users.pop(user_id, None)
        self._revision += 1
        report.updated_assets = updated
        return report
