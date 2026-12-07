from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from aegisforge.config import Settings, get_settings, public_registration_allowed
from aegisforge.db.models import UserModel
from aegisforge.db.session import get_db
from aegisforge.domain.schemas import TokenResponse, UserLogin, UserRead, UserRegister
from aegisforge.services.auth_service import (
    authenticate_user,
    create_user,
    get_current_user,
    revoke_user_tokens,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def register_user(
    payload: UserRegister,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UserModel:
    if not public_registration_allowed(settings):
        # Invite-only onboarding: no unauthenticated joins of the shared org.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public registration is disabled. Contact your organization administrator.",
        )
    user = create_user(db, payload.email, payload.password, payload.full_name)
    return user


@router.post("/login", response_model=TokenResponse)
def login_user(
    payload: UserLogin,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> TokenResponse:
    user, token = authenticate_user(db, payload.email, payload.password, settings)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    return TokenResponse(access_token=token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)) -> None:
    """Server-side sign-out: revokes every token issued to the caller (all sessions)."""
    revoke_user_tokens(db, user)
