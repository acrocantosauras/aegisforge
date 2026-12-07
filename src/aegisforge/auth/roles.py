"""Role model for organization onboarding and authorization (server-side authority)."""
from __future__ import annotations

PLATFORM_ADMIN = "platform_admin"
ORG_OWNER = "org_owner"
ORG_ADMIN = "org_admin"
MEMBER = "member"
VIEWER = "viewer"

# Legacy roles that pre-date onboarding.  "admin" behaves as an organization
# admin; "manager" keeps its review/approval privileges; "user" is a member;
# "auditor" is read-only like a viewer.
_RANK = {
    VIEWER: 1,
    "auditor": 1,
    MEMBER: 2,
    "user": 2,
    "manager": 2,
    ORG_ADMIN: 3,
    "admin": 3,
    ORG_OWNER: 4,
    PLATFORM_ADMIN: 5,
}

INVITABLE_ROLES = (ORG_OWNER, ORG_ADMIN, MEMBER, VIEWER)
READ_ONLY_ROLES = (VIEWER, "auditor")
# Roles that may see organization-wide audit/metrics data and approve requests.
ORG_PRIVILEGED_ROLES = ("admin", "manager", ORG_ADMIN, ORG_OWNER, PLATFORM_ADMIN)


def rank(role: str) -> int:
    return _RANK.get(role, 0)  # unknown role = no privilege


def is_org_privileged(role: str) -> bool:
    return role in ORG_PRIVILEGED_ROLES


def can_manage_org(role: str) -> bool:
    """May invite/manage members of its own organization."""
    return rank(role) >= rank(ORG_ADMIN)


def can_grant(actor_role: str, target_role: str) -> bool:
    """Privilege-escalation guard: only roles below the actor's, except that an
    owner (or platform admin) may grant owner.  Unknown roles are never grantable."""
    if target_role not in INVITABLE_ROLES:
        return False
    if actor_role == PLATFORM_ADMIN:
        return True
    if actor_role == ORG_OWNER:
        return True
    return rank(target_role) < rank(actor_role)
