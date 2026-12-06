"""Checkpoint retention: protects recoverable workflows, deletes only expired data, idempotent."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from aegisforge.config import Settings
from aegisforge.db.base import Base
from aegisforge.db.models import (
    ExecutionJobModel,
    RequestModel,
    UserModel,
    WorkflowCheckpointModel,
    WorkflowModel,
)
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.workflows.checkpoint_retention import RetentionPolicy, plan_cleanup, run_cleanup

NOW = datetime(2026, 11, 17, tzinfo=UTC)
OLD = NOW - timedelta(days=90)
RECENT = NOW - timedelta(days=1)
POLICY = RetentionPolicy(orphan_grace_days=7, terminal_retention_days=30, batch_size=3, max_batches=50)


@pytest.fixture()
def db(tmp_path):
    settings = Settings(environment="test", database_url=f"sqlite:///{tmp_path / 'ret.db'}")
    get_engine.cache_clear()
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    with get_session_factory(settings)() as s:
        s.add(UserModel(id="u", organization_id="o", email="u@example.com", password_hash="x", full_name="U"))
        s.commit()
        yield s


def _request(db, status):
    rid = f"req-{uuid.uuid4().hex[:8]}"
    db.add(RequestModel(id=rid, organization_id="o", requested_by="u", intent="x", status=status))
    db.commit()
    return rid


def _wf(db, *, request_id, with_workflow=True, job_status=None):
    wid = f"wf-{uuid.uuid4().hex[:8]}"
    if with_workflow:
        db.add(WorkflowModel(id=wid, organization_id="o", name="n"))
    if job_status:
        db.add(ExecutionJobModel(id=f"job-{wid}", request_id=request_id, workflow_id=wid, organization_id="o", status=job_status))
    db.commit()
    return wid


def _ckpts(db, wid, request_id, n, created):
    for i in range(n):
        db.add(
            WorkflowCheckpointModel(
                id=f"{wid}-{i}", workflow_id=wid, request_id=request_id, organization_id="o", user_id="u",
                node_name=f"n{i}", state_json="{}", created_at=created,
            )
        )
    db.commit()


def _count(db, wid=None):
    q = db.query(WorkflowCheckpointModel)
    return (q.filter(WorkflowCheckpointModel.workflow_id == wid) if wid else q).count()


def _fixture_set(db):
    done = _request(db, "completed")
    paused = _request(db, "action_requires_approval")
    running = _request(db, "executing")
    _ckpts(db, "wf-orphan-old", "req-missing", 4, OLD)  # no workflow, no job, no request
    _ckpts(db, "wf-orphan-recent", "req-missing", 3, RECENT)  # inside grace period
    w_done_old = _wf(db, request_id=done, job_status="completed")
    _ckpts(db, w_done_old, done, 5, OLD)
    w_done_recent = _wf(db, request_id=done, job_status="completed")
    _ckpts(db, w_done_recent, done, 2, RECENT)
    w_paused = _wf(db, request_id=paused, job_status="waiting_for_approval")
    _ckpts(db, w_paused, paused, 3, OLD)  # old but resumable: PROTECTED
    w_running = _wf(db, request_id=running, job_status="running")
    _ckpts(db, w_running, running, 2, OLD)
    orphan_open_request = "wf-orphan-open-request"
    _ckpts(db, orphan_open_request, paused, 2, OLD)  # no workflow/job, but its request is paused
    return {
        "orphan_old": "wf-orphan-old", "orphan_recent": "wf-orphan-recent", "done_old": w_done_old,
        "done_recent": w_done_recent, "paused": w_paused, "running": w_running, "orphan_open": orphan_open_request,
    }


def test_plan_counts_and_is_read_only(db):
    _fixture_set(db)
    total = _count(db)
    report = plan_cleanup(db, POLICY, NOW)
    assert report.dry_run and report.total_rows == total
    assert report.deletable_orphan_rows == 4  # wf-orphan-old only
    assert report.deletable_terminal_expired_rows == 5  # done_old only
    assert report.protected_rows == 3 + 2 + 2  # paused + running + orphan with open request
    assert _count(db) == total


def test_dry_run_default_deletes_nothing(db):
    _fixture_set(db)
    before = _count(db)
    report = run_cleanup(db, POLICY, now=NOW)  # dry_run defaults to True
    assert report.dry_run and report.deleted_rows == 0 and _count(db) == before


def test_execute_deletes_only_expired_and_preserves_recoverable(db):
    f = _fixture_set(db)
    report = run_cleanup(db, POLICY, dry_run=False, now=NOW)
    assert report.deleted_rows == 9 and report.batches == 3  # batch_size=3 -> bounded batches
    assert _count(db, f["orphan_old"]) == 0
    assert _count(db, f["done_old"]) == 0
    # preserved
    assert _count(db, f["orphan_recent"]) == 3, "inside grace period"
    assert _count(db, f["done_recent"]) == 2, "inside retention"
    assert _count(db, f["paused"]) == 3, "paused for approval: resumable"
    assert _count(db, f["running"]) == 2, "active job"
    assert _count(db, f["orphan_open"]) == 2, "request still open"


def test_idempotent_second_run_deletes_nothing(db):
    _fixture_set(db)
    run_cleanup(db, POLICY, dry_run=False, now=NOW)
    remaining = _count(db)
    second = run_cleanup(db, POLICY, dry_run=False, now=NOW)
    assert second.deleted_rows == 0 and _count(db) == remaining


def test_batch_limit_is_bounded_and_resumable(db):
    _fixture_set(db)
    limited = RetentionPolicy(7, 30, batch_size=2, max_batches=2)
    first = run_cleanup(db, limited, dry_run=False, now=NOW)
    assert first.deleted_rows == 4 and first.hit_batch_limit
    rest = run_cleanup(db, RetentionPolicy(7, 30, batch_size=50, max_batches=10), dry_run=False, now=NOW)
    assert first.deleted_rows + rest.deleted_rows == 9 and not rest.hit_batch_limit


def test_workflow_that_becomes_active_after_planning_is_protected(db):
    f = _fixture_set(db)
    plan = plan_cleanup(db, POLICY, NOW)
    assert plan.deletable_terminal_expired_rows == 5
    # between planning and execution the 'completed' workflow's request is reopened (retry/resume)
    wf = db.get(WorkflowModel, f["done_old"])
    req_id = db.query(WorkflowCheckpointModel).filter_by(workflow_id=wf.id).first().request_id
    db.get(RequestModel, req_id).status = "executing"
    db.commit()
    report = run_cleanup(db, POLICY, dry_run=False, now=NOW)
    assert _count(db, f["done_old"]) == 5, "re-evaluated inside the DELETE: now protected"
    assert report.deleted_rows == 4  # only the orphan rows


def test_empty_table_is_fine(db):
    report = run_cleanup(db, POLICY, dry_run=False, now=NOW)
    assert report.total_rows == 0 and report.deleted_rows == 0
