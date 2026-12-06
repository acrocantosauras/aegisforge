"""Controlled migration of EXISTING users into organizations.

Principles
- Nothing is inferred: every user->organization->role assignment is an explicit
  entry in a reviewed mapping.  No "move everyone" mode exists.
- ``plan()`` is read-only and is the default.  ``apply()`` runs only when called
  explicitly, in ONE transaction, and writes one audit event per change.
- Idempotent: an entry already satisfied is reported ``already_applied`` and
  changes nothing.
- Reversible: ``rollback()`` restores the previous organization/role recorded in
  an applied plan, but only for users still in the state the migration left them.
- Historical data is NOT moved.  A user's earlier requests/documents keep their
  old ``organization_id`` and become inaccessible to the user after the move
  (tenant isolation is by design).  The plan counts those records per user so the
  decision to proceed is informed.  Moving owned data is a separate, unimplemented
  decision.

Statuses
  ready                     will be applied by ``apply``
  already_applied           user is already in the target org with the target role
  conflict_other_org        user already belongs to a different (non-legacy) org: never moved
  conflict_role             user is in the target org with a different role: never changed
  unknown_user              no user with that email
  inactive_user             user is deactivated
  unknown_org               target organization does not exist / is inactive
  invalid_role              role is not an invitable role (platform_admin is never assignable)
  elevated_role_not_allowed org_owner / org_admin requested without ``allow_elevated``
  duplicate_mapping         the same email appears more than once (ALL of its entries are rejected)
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from aegisforge.auth import roles
from aegisforge.db.models import (
    AuditEventModel,
    DocumentModel,
    OrganizationModel,
    RequestModel,
    UserModel,
)

LEGACY_ORG = "default-org"
ELEVATED = (roles.ORG_OWNER, roles.ORG_ADMIN)
MIGRATION_ACTOR = "migration-tool"


@dataclass
class Entry:
    email: str
    organization_id: str
    role: str
    status: str = ""
    detail: str = ""
    user_id: str = ""
    from_organization_id: str = ""
    from_role: str = ""
    owned_requests: int = 0
    owned_documents: int = 0

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Plan:
    entries: list[Entry] = field(default_factory=list)
    orphan_memberships: list[dict[str, Any]] = field(default_factory=list)
    allow_elevated: bool = False

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.entries:
            out[e.status] = out.get(e.status, 0) + 1
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "allow_elevated": self.allow_elevated,
            "counts": self.counts(),
            "entries": [e.as_dict() for e in self.entries],
            "orphan_memberships": self.orphan_memberships,
        }


def normalize_mapping(raw: list[dict[str, Any]]) -> list[Entry]:
    entries: list[Entry] = []
    for item in raw:
        entries.append(
            Entry(
                email=str(item.get("email", "")).strip().lower(),
                organization_id=str(item.get("organization_id", "")).strip(),
                role=str(item.get("role", "")).strip(),
            )
        )
    return entries


def plan(db: Session, mapping: list[Entry], *, allow_elevated: bool = False) -> Plan:
    result = Plan(allow_elevated=allow_elevated)
    emails = [e.email for e in mapping]
    dupes = {e for e in emails if emails.count(e) > 1}

    for entry in mapping:
        e = Entry(**entry.__dict__)
        result.entries.append(e)
        if not e.email or not e.organization_id or not e.role:
            e.status, e.detail = "invalid_role" if not e.role else "unknown_org", "email, organization_id and role are all required"
            continue
        if e.email in dupes:
            e.status, e.detail = "duplicate_mapping", "email appears more than once; ambiguous, not applied"
            continue
        user = db.query(UserModel).filter(UserModel.email == e.email).first()
        if user is None:
            e.status = "unknown_user"
            continue
        e.user_id, e.from_organization_id, e.from_role = user.id, user.organization_id, user.role
        e.owned_requests = db.query(func.count(RequestModel.id)).filter(RequestModel.requested_by == user.id).scalar() or 0
        e.owned_documents = db.query(func.count(DocumentModel.id)).filter(DocumentModel.uploaded_by == user.id).scalar() or 0
        if not user.is_active:
            e.status = "inactive_user"
            continue
        org = db.get(OrganizationModel, e.organization_id)
        if org is None or not org.is_active:
            e.status = "unknown_org"
            continue
        if e.role not in roles.INVITABLE_ROLES:
            e.status, e.detail = "invalid_role", f"role must be one of {list(roles.INVITABLE_ROLES)}"
            continue
        if e.role in ELEVATED and not allow_elevated:
            e.status, e.detail = "elevated_role_not_allowed", "owner/admin assignment requires explicit allow_elevated"
            continue
        if user.organization_id == e.organization_id:
            e.status = "already_applied" if user.role == e.role else "conflict_role"
            if e.status == "conflict_role":
                e.detail = f"already a member as {user.role}; role changes are not part of migration"
            continue
        if user.organization_id != LEGACY_ORG:
            e.status, e.detail = "conflict_other_org", f"already belongs to {user.organization_id}; never moved"
            continue
        e.status = "ready"
        if e.owned_requests or e.owned_documents:
            e.detail = (
                f"{e.owned_requests} request(s) and {e.owned_documents} document(s) stay in {LEGACY_ORG} "
                "and will no longer be visible to the user"
            )

    known = {o.id for o in db.query(OrganizationModel.id).all()}
    for u in db.query(UserModel).all():
        if u.organization_id != LEGACY_ORG and u.organization_id not in known and u.role != roles.PLATFORM_ADMIN:
            result.orphan_memberships.append({"user_id": u.id, "email": u.email, "organization_id": u.organization_id})
    return result


def apply(db: Session, p: Plan, *, run_id: str | None = None) -> dict[str, Any]:
    """Apply every ``ready`` entry in ONE transaction (all or nothing)."""
    run_id = run_id or uuid.uuid4().hex[:12]
    applied: list[dict[str, Any]] = []
    try:
        for e in p.entries:
            if e.status != "ready":
                continue
            user = db.get(UserModel, e.user_id)
            # Re-check inside the transaction: the plan may be stale.
            if user is None or user.organization_id != LEGACY_ORG or not user.is_active:
                continue
            user.organization_id, user.role = e.organization_id, e.role
            db.add(
                AuditEventModel(
                    id=str(uuid.uuid4()), organization_id=e.organization_id, actor_id=MIGRATION_ACTOR,
                    action="membership.migrated", resource_type="user", resource_id=user.id, outcome="success",
                    event_metadata=_json({"run_id": run_id, "from_organization_id": e.from_organization_id,
                                          "from_role": e.from_role, "to_role": e.role}),
                )
            )
            applied.append(e.as_dict())
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"run_id": run_id, "applied": applied, "applied_count": len(applied)}


def rollback(db: Session, applied: list[dict[str, Any]], *, run_id: str = "rollback") -> dict[str, Any]:
    """Restore previous org/role for applied entries still in the migrated state."""
    restored, skipped = [], []
    try:
        for e in applied:
            user = db.get(UserModel, e["user_id"])
            if user is None or user.organization_id != e["organization_id"] or user.role != e["role"]:
                skipped.append({"email": e["email"], "reason": "user changed since migration; not touched"})
                continue
            user.organization_id, user.role = e["from_organization_id"], e["from_role"]
            db.add(
                AuditEventModel(
                    id=str(uuid.uuid4()), organization_id=e["from_organization_id"], actor_id=MIGRATION_ACTOR,
                    action="membership.migration_rolled_back", resource_type="user", resource_id=user.id,
                    outcome="success", event_metadata=_json({"run_id": run_id}),
                )
            )
            restored.append(e["email"])
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"restored": restored, "skipped": skipped}


def _json(data: dict[str, Any]) -> str:
    import json

    return json.dumps(data)
