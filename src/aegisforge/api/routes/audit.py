from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from aegisforge.auth.roles import ORG_PRIVILEGED_ROLES
from aegisforge.db.models import AuditEventModel, UserModel
from aegisforge.db.session import get_db
from aegisforge.domain.schemas import AuditEventRead
from aegisforge.services.auth_service import get_current_user

router = APIRouter(prefix="/audit", tags=["audit"])

_PRIVILEGED_ROLES = ORG_PRIVILEGED_ROLES


def _scoped_query(db: Session, user: UserModel):
    """Org-scoped audit query; non-privileged users only see their own events.

    Self-registered users share a default organization, so an org-only filter
    would expose every user's actions to every other user.
    """
    query = db.query(AuditEventModel).filter(
        AuditEventModel.organization_id == user.organization_id
    )
    if user.role not in _PRIVILEGED_ROLES:
        query = query.filter(AuditEventModel.actor_id == user.id)
    return query


@router.get("", response_model=dict)
def list_audit_events(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> dict:
    """List audit events for the caller's organization (tenant-isolated)."""
    events = (
        _scoped_query(db, user)
        .order_by(AuditEventModel.created_at.desc())
        .limit(limit)
        .all()
    )
    return {"events": [AuditEventRead.model_validate(e) for e in events]}


@router.get("/events", response_model=list[AuditEventRead])
def list_audit_events_legacy(
    limit: int = Query(default=20, ge=1, le=200),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> list[AuditEventModel]:
    """List audit events for the caller's organization (legacy path)."""
    events = (
        _scoped_query(db, user)
        .order_by(AuditEventModel.created_at.desc())
        .limit(limit)
        .all()
    )
    return events
