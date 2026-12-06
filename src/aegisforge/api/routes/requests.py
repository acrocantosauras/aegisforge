from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from aegisforge.db.models import RequestModel, UserModel
from aegisforge.db.session import get_db
from aegisforge.domain.models import RequestStatus
from aegisforge.domain.schemas import RequestCreate, RequestRead, RequestStatusUpdate
from aegisforge.services.auth_service import get_current_user, require_writer
from aegisforge.services.request_service import cancel_request, create_request, get_request

router = APIRouter(prefix="/requests", tags=["requests"])


@router.post("", response_model=RequestRead, status_code=status.HTTP_201_CREATED)
def create_request_route(
    payload: RequestCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_writer),
) -> RequestModel:
    request = create_request(db, user.id, user.organization_id, payload.intent, payload.context)
    return request


@router.get("", response_model=list[RequestRead])
def list_requests_route(
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> list[RequestModel]:
    """List the caller's own requests (org + owner scoped).

    SECURITY: registration currently places all self-registered users in a
    shared default organization, so an org-only filter would expose every
    user's intents/context to every other user.  Owner scoping keeps the
    history view private per user; the organization filter remains as the
    hard tenant boundary.
    """
    requests = (
        db.query(RequestModel)
        .filter(
            RequestModel.organization_id == user.organization_id,
            RequestModel.requested_by == user.id,
        )
        .order_by(RequestModel.created_at.desc())
        .limit(100)
        .all()
    )
    return requests


@router.get("/{request_id}", response_model=RequestRead)
def get_request_route(
    request_id: str,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> RequestModel:
    request = get_request(db, request_id)
    if request.organization_id != user.organization_id or request.requested_by != user.id:
        # 404 (never 403): must not confirm the existence of another user's request.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
    return request


@router.patch("/{request_id}/status", response_model=RequestRead)
def update_request_status_route(
    request_id: str,
    payload: RequestStatusUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> RequestModel:
    request = get_request(db, request_id)
    if request.organization_id != user.organization_id or request.requested_by != user.id:
        # 404 (never 403): must not confirm the existence of another user's request.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
    # SECURITY: status is owned by the execution engine.  Clients may only
    # cancel a request that has not reached a terminal state; allowing
    # arbitrary values would let a user forge "completed" results.
    if payload.status != RequestStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Clients may only set status to 'cancelled'",
        )
    if not cancel_request(db, request_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Request is already in a terminal state",
        )
    db.refresh(request)
    return request
