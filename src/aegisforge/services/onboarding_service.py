"""Invite-only organization onboarding: provisioning, invitations, membership.

Security properties:
- Invitation tokens are 256-bit random; only their SHA-256 is stored; the raw
  token is returned exactly once at creation and never logged or audited.
- Acceptance is a single conditional UPDATE (accepted_at/revoked_at IS NULL and
  not expired), so a token is single-use even under concurrent submission.
- Role grants are validated server-side (``roles.can_grant``).
- Every administrative action writes an audit event (without secrets).
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aegisforge.auth import roles
from aegisforge.auth.security import hash_password
from aegisforge.db.models import InvitationModel, OrganizationModel, UserModel
from aegisforge.services.audit_service import record_audit_event


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def create_organization(
    db: Session, *, name: str, owner_email: str, actor: UserModel, expiry_hours: int
) -> tuple[OrganizationModel, InvitationModel, str]:
    """Platform-admin-only provisioning: org + owner invitation."""
    if actor.role != roles.PLATFORM_ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Platform admin required")
    org = OrganizationModel(id=f"org-{uuid.uuid4().hex[:16]}", name=name.strip(), created_by=actor.id)
    db.add(org)
    db.commit()
    record_audit_event(
        db, organization_id=org.id, actor_id=actor.id, action="organization.created",
        resource_type="organization", resource_id=org.id, outcome="success", metadata={"name": org.name},
    )
    invitation, token = _issue(
        db, org_id=org.id, email=owner_email, role=roles.ORG_OWNER, actor=actor, expiry_hours=expiry_hours
    )
    return org, invitation, token


def _issue(
    db: Session, *, org_id: str, email: str, role: str, actor: UserModel, expiry_hours: int
) -> tuple[InvitationModel, str]:
    token = secrets.token_urlsafe(32)
    inv = InvitationModel(
        id=str(uuid.uuid4()),
        organization_id=org_id,
        email=email.lower(),
        role=role,
        token_hash=hash_token(token),
        invited_by=actor.id,
        expires_at=datetime.now(UTC) + timedelta(hours=expiry_hours),
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    record_audit_event(
        db, organization_id=org_id, actor_id=actor.id, action="invitation.created",
        resource_type="invitation", resource_id=inv.id, outcome="success",
        metadata={"email": inv.email, "role": role},
    )
    return inv, token


def _authorize_org(db: Session, actor: UserModel, org_id: str) -> OrganizationModel:
    """Actor must manage this org (own org, or platform admin). 404 otherwise."""
    org = db.get(OrganizationModel, org_id)
    own = actor.organization_id == org_id
    if org is None or not (own or actor.role == roles.PLATFORM_ADMIN):
        raise _not_found()
    if not roles.can_manage_org(actor.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient role")
    if not org.is_active:
        raise _not_found()
    return org


def create_invitation(
    db: Session, *, actor: UserModel, org_id: str, email: str, role: str, expiry_hours: int
) -> tuple[InvitationModel, str]:
    _authorize_org(db, actor, org_id)
    if not roles.can_grant(actor.role, role):
        record_audit_event(
            db, organization_id=org_id, actor_id=actor.id, action="invitation.denied",
            resource_type="invitation", resource_id="-", outcome="denied", metadata={"role": role},
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot grant this role")
    if db.query(UserModel).filter(UserModel.email == email.lower()).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email cannot be invited")
    now = datetime.now(UTC)
    pending = (
        db.query(InvitationModel)
        .filter(
            InvitationModel.organization_id == org_id,
            InvitationModel.email == email.lower(),
            InvitationModel.accepted_at.is_(None),
            InvitationModel.revoked_at.is_(None),
        )
        .all()
    )
    if any((i.expires_at if i.expires_at.tzinfo else i.expires_at.replace(tzinfo=UTC)) > now for i in pending):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A pending invitation already exists for this email; revoke it first",
        )
    return _issue(db, org_id=org_id, email=email, role=role, actor=actor, expiry_hours=expiry_hours)


def list_invitations(db: Session, *, actor: UserModel, org_id: str) -> list[InvitationModel]:
    _authorize_org(db, actor, org_id)
    return (
        db.query(InvitationModel)
        .filter(InvitationModel.organization_id == org_id)
        .order_by(InvitationModel.created_at.desc())
        .limit(200)
        .all()
    )


def revoke_invitation(db: Session, *, actor: UserModel, org_id: str, invitation_id: str) -> None:
    _authorize_org(db, actor, org_id)
    result = db.execute(
        update(InvitationModel)
        .where(
            InvitationModel.id == invitation_id,
            InvitationModel.organization_id == org_id,
            InvitationModel.accepted_at.is_(None),
            InvitationModel.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if not result.rowcount:  # type: ignore[attr-defined]
        raise _not_found()
    record_audit_event(
        db, organization_id=org_id, actor_id=actor.id, action="invitation.revoked",
        resource_type="invitation", resource_id=invitation_id, outcome="success",
    )


def accept_invitation(db: Session, *, token: str, password: str, full_name: str) -> UserModel:
    """Public endpoint logic. All failures are one uniform 400 (no oracle)."""
    bad = HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired invitation")
    inv = db.query(InvitationModel).filter(InvitationModel.token_hash == hash_token(token)).first()
    if inv is None:
        raise bad
    now = datetime.now(UTC)
    org = db.get(OrganizationModel, inv.organization_id)
    if org is None or not org.is_active or db.query(UserModel).filter(UserModel.email == inv.email).first():
        raise bad
    # Atomic single-use claim: only one concurrent acceptor can flip accepted_at.
    claim = db.execute(
        update(InvitationModel)
        .where(
            InvitationModel.id == inv.id,
            InvitationModel.accepted_at.is_(None),
            InvitationModel.revoked_at.is_(None),
            InvitationModel.expires_at > now,
        )
        .values(accepted_at=now)
        .execution_options(synchronize_session=False)  # compare in SQL, not in Python
    )
    if not claim.rowcount:  # type: ignore[attr-defined]
        db.rollback()
        raise bad
    # The claim and the account creation are ONE transaction: if the user cannot
    # be created (e.g. a concurrent acceptance of another invitation for the same
    # email won the unique constraint) the claim is rolled back too, so an
    # invitation is never consumed without producing an account.
    user = UserModel(
        id=str(uuid.uuid4()), organization_id=inv.organization_id, email=inv.email,
        password_hash=hash_password(password), full_name=full_name, role=inv.role,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise bad from None
    db.refresh(user)
    record_audit_event(
        db, organization_id=inv.organization_id, actor_id=user.id, action="invitation.accepted",
        resource_type="invitation", resource_id=inv.id, outcome="success", metadata={"role": inv.role},
    )
    return user


def _target_member(db: Session, actor: UserModel, org_id: str, user_id: str) -> UserModel:
    _authorize_org(db, actor, org_id)
    target = db.query(UserModel).filter(UserModel.id == user_id, UserModel.organization_id == org_id).first()
    if target is None:
        raise _not_found()
    return target


def _owner_count(db: Session, org_id: str) -> int:
    return (
        db.query(UserModel)
        .filter(UserModel.organization_id == org_id, UserModel.role == roles.ORG_OWNER, UserModel.is_active.is_(True))
        .count()
    )


def list_members(db: Session, *, actor: UserModel, org_id: str) -> list[UserModel]:
    _authorize_org(db, actor, org_id)
    return db.query(UserModel).filter(UserModel.organization_id == org_id).order_by(UserModel.created_at).limit(500).all()


def change_member_role(db: Session, *, actor: UserModel, org_id: str, user_id: str, new_role: str) -> UserModel:
    target = _target_member(db, actor, org_id, user_id)
    # Must be allowed to grant the new role AND to modify the target's current role.
    outranked = actor.role != roles.PLATFORM_ADMIN and roles.rank(target.role) > roles.rank(actor.role)
    if not roles.can_grant(actor.role, new_role) or outranked:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot assign this role")
    if target.role == roles.ORG_OWNER and new_role != roles.ORG_OWNER and _owner_count(db, org_id) <= 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Organization must keep an owner")
    old = target.role
    target.role = new_role
    db.commit()
    record_audit_event(
        db, organization_id=org_id, actor_id=actor.id, action="membership.role_changed",
        resource_type="user", resource_id=target.id, outcome="success", metadata={"from": old, "to": new_role},
    )
    return target


def remove_member(db: Session, *, actor: UserModel, org_id: str, user_id: str) -> None:
    target = _target_member(db, actor, org_id, user_id)
    if actor.role != roles.PLATFORM_ADMIN and roles.rank(target.role) > roles.rank(actor.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot remove this member")
    if target.role == roles.ORG_OWNER and _owner_count(db, org_id) <= 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Organization must keep an owner")
    target.is_active = False  # get_current_user rejects inactive users
    target.token_version = (target.token_version or 0) + 1  # and every token they hold is revoked
    db.commit()
    record_audit_event(
        db, organization_id=org_id, actor_id=actor.id, action="membership.removed",
        resource_type="user", resource_id=target.id, outcome="success",
    )
