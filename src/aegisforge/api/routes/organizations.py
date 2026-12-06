"""Organization onboarding API (invite-only)."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy.orm import Session

from aegisforge.config import Settings, get_settings
from aegisforge.db.models import OrganizationModel, UserModel
from aegisforge.db.session import get_db
from aegisforge.services import onboarding_service as svc
from aegisforge.services.auth_service import get_current_user
from aegisforge.services.invitation_delivery import DeliveryResult, deliver_invitation

router = APIRouter(prefix="/organizations", tags=["organizations"])
accept_router = APIRouter(prefix="/auth", tags=["auth"])


class OrganizationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    owner_email: EmailStr


class InvitationCreate(BaseModel):
    email: EmailStr
    role: str


class InvitationRead(BaseModel):
    id: str
    organization_id: str
    email: str
    role: str
    expires_at: datetime
    accepted_at: datetime | None = None
    revoked_at: datetime | None = None
    model_config = ConfigDict(from_attributes=True)


class DeliveryRead(BaseModel):
    method: str
    status: str  # sent | not_delivered | failed
    detail: str = ""


class InvitationCreated(InvitationRead):
    # Shown once; only its hash is stored.  Omitted when the invitation was
    # actually delivered (email/outbox) so the secret is not shown needlessly.
    token: str | None = None
    delivery: DeliveryRead | None = None


class OrganizationCreated(BaseModel):
    organization_id: str
    name: str
    owner_invitation: InvitationCreated


class AcceptInvitation(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=255)


class MemberRead(BaseModel):
    id: str
    email: str
    full_name: str
    role: str
    is_active: bool = True
    model_config = ConfigDict(from_attributes=True)


class RoleChange(BaseModel):
    role: str


def _created(inv, token: str, delivery: DeliveryResult | None = None) -> InvitationCreated:
    delivered = delivery is not None and delivery.status == "sent" and delivery.method == "smtp"
    return InvitationCreated(
        **InvitationRead.model_validate(inv).model_dump(),
        token=None if delivered else token,
        delivery=DeliveryRead(method=delivery.method, status=delivery.status, detail=delivery.detail) if delivery else None,
    )


@router.post("", response_model=OrganizationCreated, status_code=status.HTTP_201_CREATED)
def create_organization(
    payload: OrganizationCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> OrganizationCreated:
    org, inv, token = svc.create_organization(
        db, name=payload.name, owner_email=payload.owner_email, actor=user,
        expiry_hours=settings.invitation_expiry_hours,
    )
    # The owner invitation goes through the configured delivery method like any other.
    delivery = deliver_invitation(
        settings, invitation_id=inv.id, email=inv.email, org_name=org.name, role=inv.role, token=token,
    )
    return OrganizationCreated(organization_id=org.id, name=org.name, owner_invitation=_created(inv, token, delivery))


@router.post("/{org_id}/invitations", response_model=InvitationCreated, status_code=status.HTTP_201_CREATED)
def create_invitation(
    org_id: str,
    payload: InvitationCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> InvitationCreated:
    inv, token = svc.create_invitation(
        db, actor=user, org_id=org_id, email=payload.email, role=payload.role,
        expiry_hours=settings.invitation_expiry_hours,
    )
    org = db.get(OrganizationModel, org_id)
    delivery = deliver_invitation(
        settings, invitation_id=inv.id, email=inv.email, org_name=org.name if org else "your organization",
        role=inv.role, token=token,
    )
    return _created(inv, token, delivery)


@router.get("/{org_id}/invitations", response_model=list[InvitationRead])
def list_invitations(org_id: str, db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)):
    return svc.list_invitations(db, actor=user, org_id=org_id)


@router.delete("/{org_id}/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_invitation(
    org_id: str, invitation_id: str, db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)
) -> None:
    svc.revoke_invitation(db, actor=user, org_id=org_id, invitation_id=invitation_id)


@router.get("/{org_id}/members", response_model=list[MemberRead])
def list_members(org_id: str, db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)):
    return svc.list_members(db, actor=user, org_id=org_id)


@router.patch("/{org_id}/members/{user_id}", response_model=MemberRead)
def change_role(
    org_id: str, user_id: str, payload: RoleChange,
    db: Session = Depends(get_db), user: UserModel = Depends(get_current_user),
):
    return svc.change_member_role(db, actor=user, org_id=org_id, user_id=user_id, new_role=payload.role)


@router.delete("/{org_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_member(
    org_id: str, user_id: str, db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)
) -> None:
    svc.remove_member(db, actor=user, org_id=org_id, user_id=user_id)


@accept_router.post("/accept-invitation", status_code=status.HTTP_201_CREATED, response_model=MemberRead)
def accept_invitation(payload: AcceptInvitation, db: Session = Depends(get_db)):
    return svc.accept_invitation(db, token=payload.token, password=payload.password, full_name=payload.full_name)


class MeRead(BaseModel):
    id: str
    email: str
    full_name: str
    role: str
    organization_id: str
    organization_name: str | None = None
    # Server-computed UI hints. The backend still enforces every action.
    can_execute: bool
    can_manage_members: bool
    grantable_roles: list[str]


@accept_router.get("/me", response_model=MeRead)
def me(db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)) -> MeRead:
    from aegisforge.auth import roles

    org = db.get(OrganizationModel, user.organization_id)
    manages = roles.can_manage_org(user.role) and (org is not None or user.role == roles.PLATFORM_ADMIN)
    return MeRead(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        organization_id=user.organization_id,
        organization_name=org.name if org else None,
        can_execute=user.role not in roles.READ_ONLY_ROLES,
        can_manage_members=bool(manages),
        grantable_roles=[r for r in roles.INVITABLE_ROLES if roles.can_grant(user.role, r)] if manages else [],
    )
