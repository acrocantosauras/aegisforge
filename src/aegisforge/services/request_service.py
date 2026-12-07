from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from aegisforge.db.models import RequestModel, TaskModel
from aegisforge.domain.models import RequestStatus


def create_request(db: Session, user_id: str, organization_id: str, intent: str, context: dict[str, Any] | None = None) -> RequestModel:
    request = RequestModel(
        id=str(uuid.uuid4()),
        organization_id=organization_id,
        requested_by=user_id,
        intent=intent,
        status=RequestStatus.CREATED.value,
        context=json.dumps(context or {}),
    )
    db.add(request)
    db.commit()
    db.refresh(request)
    return request


def get_request(db: Session, request_id: str) -> RequestModel:
    request = db.query(RequestModel).filter(RequestModel.id == request_id).first()
    if request is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
    return request


TERMINAL_STATUSES = (
    RequestStatus.COMPLETED.value,
    RequestStatus.FAILED.value,
    RequestStatus.CANCELLED.value,
)


def update_request_status(db: Session, request_id: str, status: RequestStatus) -> RequestModel:
    """Engine-side status transition.

    ``cancelled`` is sticky: the update is a single conditional UPDATE, so a
    late execution/worker write can never overwrite a user cancellation
    (no read-then-write window).
    """
    from sqlalchemy import update

    request = get_request(db, request_id)  # 404 if missing
    if status != RequestStatus.CANCELLED:
        db.execute(
            update(RequestModel)
            .where(RequestModel.id == request_id, RequestModel.status != RequestStatus.CANCELLED.value)
            .values(status=status.value)
        )
    else:
        db.execute(
            update(RequestModel)
            .where(RequestModel.id == request_id)
            .values(status=status.value)
        )
    db.commit()
    db.refresh(request)
    return request


def cancel_request(db: Session, request_id: str) -> bool:
    """Atomically cancel a non-terminal request. Returns False if already terminal."""
    from sqlalchemy import update

    from aegisforge.db.models import ExecutionJobModel

    result = db.execute(
        update(RequestModel)
        .where(RequestModel.id == request_id, RequestModel.status.notin_(TERMINAL_STATUSES))
        .values(status=RequestStatus.CANCELLED.value)
    )
    cancelled = (result.rowcount or 0) > 0  # type: ignore[attr-defined]
    if cancelled:
        # Same transaction: queued/running job rows become cancelled so a worker
        # that claims the job (or a recovery pass) sees a terminal state.
        db.execute(
            update(ExecutionJobModel)
            .where(
                ExecutionJobModel.request_id == request_id,
                ExecutionJobModel.status.in_(
                    ("queued", "running", "retrying", "waiting_for_approval")
                ),
            )
            .values(status="cancelled")
        )
    db.commit()
    return cancelled


def is_request_cancelled(db: Session, request_id: str) -> bool:
    """Read the authoritative request status (a column query, not a cached ORM object).

    Side-effect free: it never commits or rolls back the caller's transaction.
    Under PostgreSQL's default READ COMMITTED isolation each query sees the latest
    committed value; callers that need a fresh view with other isolation levels
    should pass a dedicated short-lived session (as the worker's probe does).
    """
    status_value = db.query(RequestModel.status).filter(RequestModel.id == request_id).scalar()
    return status_value == RequestStatus.CANCELLED.value


def create_task(db: Session, request_id: str, title: str, description: str, agent_type: str, dependencies: list[str] | None = None) -> TaskModel:
    task = TaskModel(
        id=str(uuid.uuid4()),
        request_id=request_id,
        title=title,
        description=description,
        agent_type=agent_type,
        status=RequestStatus.CREATED.value,
        dependencies=json.dumps(dependencies or []),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task
