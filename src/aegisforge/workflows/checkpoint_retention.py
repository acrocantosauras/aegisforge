"""Checkpoint retention: bounded, idempotent, dry-run-capable cleanup.

Findings that motivate this (dev database, 2026-11): ``workflow_checkpoints`` is
a soft reference table (no FK to ``workflows``); nothing ever deleted rows.
Real workflows hold a median of 13 checkpoint rows; 30,328 of 32,944 rows
belonged to workflow ids with no ``workflows`` row, no job and (mostly) no
request, i.e. leftovers of test fixtures.

Policy (a row is DELETABLE only if it is not protected):

PROTECTED (never deleted)
  * the workflow has a job in queued / running / retrying / waiting_for_approval, or
  * the checkpoint's request exists and is not terminal (this includes
    ``action_requires_approval``, i.e. a workflow paused for a human decision).
  These are exactly the workflows that can be resumed from a checkpoint.

DELETABLE once not protected, when
  * ORPHAN: no ``workflows`` row and no job exist for the workflow id, and the
    row is older than ``orphan_grace_days``; or
  * TERMINAL-EXPIRED: the workflow exists but is finished (request/job terminal)
    and the row is older than ``terminal_retention_days``.

The protection test is repeated inside every DELETE statement, so a workflow
that becomes active between planning and deletion is still protected.
Deletion is done in bounded batches by primary key; running it twice deletes
nothing the second time.  Default mode is a dry run.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, exists, func, not_, or_, select
from sqlalchemy.orm import Session

from aegisforge.db.models import (
    ExecutionJobModel,
    RequestModel,
    WorkflowCheckpointModel,
    WorkflowModel,
)

logger = logging.getLogger(__name__)

ACTIVE_JOB_STATUSES = ("queued", "running", "retrying", "waiting_for_approval")
TERMINAL_REQUEST_STATUSES = ("completed", "failed", "cancelled")


@dataclass(frozen=True)
class RetentionPolicy:
    orphan_grace_days: int = 7
    terminal_retention_days: int = 30
    batch_size: int = 500
    max_batches: int = 100


@dataclass
class CleanupReport:
    dry_run: bool
    total_rows: int = 0
    protected_rows: int = 0
    deletable_orphan_rows: int = 0
    deletable_terminal_expired_rows: int = 0
    deleted_rows: int = 0
    batches: int = 0
    hit_batch_limit: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def deletable_rows(self) -> int:
        return self.deletable_orphan_rows + self.deletable_terminal_expired_rows

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "deletable_rows": self.deletable_rows}


K = WorkflowCheckpointModel


def _protected():  # type: ignore[no-untyped-def]
    active_job = exists().where(
        and_(ExecutionJobModel.workflow_id == K.workflow_id, ExecutionJobModel.status.in_(ACTIVE_JOB_STATUSES))
    )
    open_request = exists().where(
        and_(RequestModel.id == K.request_id, RequestModel.status.notin_(TERMINAL_REQUEST_STATUSES))
    )
    return or_(active_job, open_request)


def _has_owner():  # type: ignore[no-untyped-def]
    return or_(
        exists().where(WorkflowModel.id == K.workflow_id),
        exists().where(ExecutionJobModel.workflow_id == K.workflow_id),
    )


def _deletable(policy: RetentionPolicy, now: datetime):  # type: ignore[no-untyped-def]
    orphan_cutoff = now - timedelta(days=policy.orphan_grace_days)
    terminal_cutoff = now - timedelta(days=policy.terminal_retention_days)
    orphan = and_(not_(_has_owner()), K.created_at < orphan_cutoff)
    expired = and_(_has_owner(), K.created_at < terminal_cutoff)
    return and_(not_(_protected()), or_(orphan, expired)), orphan, expired


def plan_cleanup(db: Session, policy: RetentionPolicy | None = None, now: datetime | None = None) -> CleanupReport:
    """Count what a cleanup would delete.  Read-only."""
    policy = policy or RetentionPolicy()
    now = now or datetime.now(UTC)
    _, orphan, expired = _deletable(policy, now)
    report = CleanupReport(dry_run=True)
    report.total_rows = db.scalar(select(func.count()).select_from(K)) or 0
    report.protected_rows = db.scalar(select(func.count()).select_from(K).where(_protected())) or 0
    report.deletable_orphan_rows = db.scalar(select(func.count()).select_from(K).where(and_(not_(_protected()), orphan))) or 0
    report.deletable_terminal_expired_rows = (
        db.scalar(select(func.count()).select_from(K).where(and_(not_(_protected()), expired))) or 0
    )
    return report


def run_cleanup(
    db: Session,
    policy: RetentionPolicy | None = None,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
) -> CleanupReport:
    """Delete (or, by default, only report) expired checkpoint rows in bounded batches."""
    policy = policy or RetentionPolicy()
    now = now or datetime.now(UTC)
    report = plan_cleanup(db, policy, now)
    report.dry_run = dry_run
    if dry_run:
        logger.info("checkpoint cleanup dry-run: %s", report.as_dict())
        return report

    deletable, _, _ = _deletable(policy, now)
    for _ in range(policy.max_batches):
        # Re-evaluate the full predicate in the batch itself: a workflow that
        # became active since planning is protected by the same statement.
        batch_ids = select(K.id).where(deletable).order_by(K.created_at).limit(policy.batch_size)
        result = db.execute(delete(K).where(K.id.in_(batch_ids)).execution_options(synchronize_session=False))
        db.commit()
        n = result.rowcount or 0  # type: ignore[attr-defined]
        if n == 0:
            break
        report.deleted_rows += n
        report.batches += 1
    else:
        report.hit_batch_limit = True
        report.notes.append("batch limit reached; run again to continue")
    logger.info("checkpoint cleanup executed: deleted=%d batches=%d", report.deleted_rows, report.batches)
    return report
