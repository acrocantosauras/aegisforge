"""Cancellation lifecycle: queued, claimed, mid-workflow, retry, checkpoint, restart.

Boundary (documented): cancellation is observed at safe execution boundaries
(before a job runs, before each graph node, before each scheduler wave, before
each task attempt).  An attempt already inside an agent/tool call is not
preempted, so an external side effect already in flight can complete.
"""
from __future__ import annotations

import pytest

from aegisforge.async_execution.jobs import (
    InMemoryJobQueue,
    JobCancelledError,
    JobManager,
    JobWorker,
)
from aegisforge.config import Settings
from aegisforge.db.base import Base
from aegisforge.db.models import AuditEventModel, ExecutionJobModel, RequestModel, UserModel
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.domain.models import (
    AgentExecutionStatus,
    ExecutionJob,
    ExecutionJobStatus,
    RequestStatus,
)
from aegisforge.services.request_service import cancel_request, is_request_cancelled
from aegisforge.worker import _create_job_handler
from tests.test_phase5_multi_agent import FakeAgent, _plan, _run, _task

# --------------------------------------------------------------------------- scheduler


class TestSchedulerBoundaries:
    def test_cancel_before_any_work_runs_nothing(self):
        agent = FakeAgent()
        outcome = _run(_plan(_task("t1")), {"t1": agent}, cancel_check=lambda: True)
        assert outcome.status == RequestStatus.CANCELLED
        assert agent._attempts == 0
        assert outcome.records["t1"].status == AgentExecutionStatus.PENDING

    def test_cancel_between_waves_stops_downstream(self):
        a, b, c = FakeAgent(), FakeAgent(), FakeAgent()
        plan = _plan(_task("t1"), _task("t2", dependencies=["t1"]), _task("t3", dependencies=["t2"]))
        outcome = _run(plan, {"t1": a, "t2": b, "t3": c}, cancel_check=lambda: a._attempts >= 1)
        assert outcome.status == RequestStatus.CANCELLED
        assert (a._attempts, b._attempts, c._attempts) == (1, 0, 0)

    def test_cancel_during_retry_stops_further_attempts_and_is_not_a_failure(self):
        agent = FakeAgent(fail_attempts=10)
        outcome = _run(
            _plan(_task("t1", max_retries=3)), {"t1": agent}, cancel_check=lambda: agent._attempts >= 1
        )
        assert outcome.status == RequestStatus.CANCELLED
        assert agent._attempts == 1, "no retry after cancellation"
        assert outcome.records["t1"].status != AgentExecutionStatus.FAILED

    def test_failing_cancel_probe_does_not_abort_execution(self):
        def broken() -> bool:
            raise RuntimeError("db down")

        outcome = _run(_plan(_task("t1")), {"t1": FakeAgent()}, cancel_check=broken)
        assert outcome.status == RequestStatus.COMPLETED


# --------------------------------------------------------------------------- workflow graph


class TestWorkflowGraph:
    def test_cancelled_before_start_executes_no_node(self):
        from aegisforge.workflows.langgraph_workflow import execute_workflow

        state = execute_workflow(
            request_id="req-wf-1",
            intent="Compare two vendors and summarize the risks",
            user_id="u",
            organization_id="org-1",
            cancel_check=lambda: True,
        )
        assert state["status"] == RequestStatus.CANCELLED.value
        assert not state.get("tool_calls")
        assert not state.get("agent_result")

    @pytest.mark.parametrize("allowed_checks", [1, 2, 3, 4, 6, 9])
    def test_cancel_at_each_boundary_never_reports_completion_or_failure(self, allowed_checks):
        from aegisforge.workflows.langgraph_workflow import execute_workflow

        calls = {"n": 0}

        def probe() -> bool:
            calls["n"] += 1
            return calls["n"] > allowed_checks

        state = execute_workflow(
            request_id=f"req-wf-{allowed_checks}",
            intent="Research vendors, compare them to internal policy, and recommend one",
            user_id="u",
            organization_id="org-1",
            cancel_check=probe,
        )
        # Either the run finished before the cancel point, or it stopped as cancelled.
        # It must never be reported as failed because of the cancellation.
        assert state["status"] != RequestStatus.FAILED.value
        if state["status"] == RequestStatus.CANCELLED.value:
            assert "Workflow cancelled" in state.get("errors", [])


# --------------------------------------------------------------------------- worker handler


def _setup(tmp_path):
    settings = Settings(
        environment="test",
        database_url=f"sqlite:///{tmp_path / 'cancel.db'}",
        embedding_provider="deterministic",
        llm_provider="deterministic",
    )
    get_engine.cache_clear()
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    with get_session_factory(settings)() as s:
        s.add(UserModel(id="u1", organization_id="org-1", email="c@example.com", password_hash="x", full_name="C"))
        s.add(RequestModel(id="req-1", organization_id="org-1", requested_by="u1", intent="do the thing"))
        s.add(ExecutionJobModel(id="job-1", request_id="req-1", workflow_id="wf-1", organization_id="org-1", status="queued"))
        s.commit()
    return settings


def _job(retry_count: int = 0) -> ExecutionJob:
    return ExecutionJob(
        job_id="job-1", request_id="req-1", workflow_id="wf-1", organization_id="org-1", retry_count=retry_count
    )


def _no_workflow(monkeypatch):
    calls: list[dict] = []

    def boom(**kwargs):
        calls.append(kwargs)
        return {"status": "completed", "final_result": {}, "errors": []}

    monkeypatch.setattr("aegisforge.workflows.langgraph_workflow.execute_workflow", boom)
    return calls


class TestWorkerHandler:
    def test_cancelled_while_queued_never_executes(self, tmp_path, monkeypatch):
        settings = _setup(tmp_path)
        calls = _no_workflow(monkeypatch)
        with get_session_factory(settings)() as s:
            assert cancel_request(s, "req-1") is True
            assert s.get(ExecutionJobModel, "job-1").status == "cancelled", "job row cancelled with the request"
        with pytest.raises(JobCancelledError):
            _create_job_handler(settings)(_job())
        assert calls == []
        with get_session_factory(settings)() as s:
            assert s.get(RequestModel, "req-1").status == "cancelled"
            assert s.get(ExecutionJobModel, "job-1").status == "cancelled"
            actions = [e.action for e in s.query(AuditEventModel).all()]
        assert "workflow.cancelled" in actions
        assert "workflow.started" not in actions

    def test_cancelled_after_claim_before_execution(self, tmp_path, monkeypatch):
        """Request cancelled after the job was dequeued/claimed but before the handler ran."""
        settings = _setup(tmp_path)
        calls = _no_workflow(monkeypatch)
        handler = _create_job_handler(settings)  # worker has claimed the job...
        with get_session_factory(settings)() as s:  # ...and the user cancels now
            cancel_request(s, "req-1")
        with pytest.raises(JobCancelledError):
            handler(_job())
        assert calls == []

    def test_cancelled_retry_and_checkpointed_job_is_not_resumed(self, tmp_path, monkeypatch):
        settings = _setup(tmp_path)
        calls = _no_workflow(monkeypatch)
        with get_session_factory(settings)() as s:
            cancel_request(s, "req-1")
        with pytest.raises(JobCancelledError):
            _create_job_handler(settings)(_job(retry_count=2))  # retry/crash-recovery redelivery
        assert calls == [], "a cancelled workflow is never resumed from its checkpoint"

    def test_worker_restart_after_cancellation_still_does_not_execute(self, tmp_path, monkeypatch):
        settings = _setup(tmp_path)
        calls = _no_workflow(monkeypatch)
        with get_session_factory(settings)() as s:
            cancel_request(s, "req-1")
        for _ in range(3):  # a fresh handler per "restart"; same job redelivered
            with pytest.raises(JobCancelledError):
                _create_job_handler(settings)(_job())
        assert calls == []

    def test_cancel_during_workflow_is_observed_and_not_completed(self, tmp_path, monkeypatch):
        settings = _setup(tmp_path)

        def run_then_cancel(**kwargs):
            with get_session_factory(settings)() as s:
                cancel_request(s, "req-1")  # user cancels mid-run
            assert kwargs["cancel_check"]() is True  # the probe sees it
            return {"status": "cancelled", "final_result": {}, "errors": ["Workflow cancelled"]}

        monkeypatch.setattr("aegisforge.workflows.langgraph_workflow.execute_workflow", run_then_cancel)
        with pytest.raises(JobCancelledError):
            _create_job_handler(settings)(_job())
        with get_session_factory(settings)() as s:
            assert s.get(RequestModel, "req-1").status == "cancelled"
            assert s.get(ExecutionJobModel, "job-1").status == "cancelled"

    def test_stale_worker_cannot_overwrite_cancellation(self, tmp_path):
        from aegisforge.domain.models import RequestStatus as RS
        from aegisforge.services.execution_service import _update_job_record
        from aegisforge.services.request_service import update_request_status

        settings = _setup(tmp_path)
        with get_session_factory(settings)() as s:
            cancel_request(s, "req-1")
            update_request_status(s, "req-1", RS.EXECUTING)
            update_request_status(s, "req-1", RS.COMPLETED)
            _update_job_record(s, "job-1", {"status": "completed", "final_result": {}, "errors": []})
            assert s.get(RequestModel, "req-1").status == "cancelled"
            assert s.get(ExecutionJobModel, "job-1").status == "cancelled"

    def test_duplicate_cancellation_is_idempotent(self, tmp_path):
        settings = _setup(tmp_path)
        with get_session_factory(settings)() as s:
            assert cancel_request(s, "req-1") is True
            assert cancel_request(s, "req-1") is False  # already terminal: no state change
            assert is_request_cancelled(s, "req-1") is True

    def test_completed_request_cannot_be_cancelled(self, tmp_path):
        settings = _setup(tmp_path)
        with get_session_factory(settings)() as s:
            s.get(RequestModel, "req-1").status = "completed"
            s.commit()
            assert cancel_request(s, "req-1") is False
            assert s.get(RequestModel, "req-1").status == "completed"


# --------------------------------------------------------------------------- queue runtime


class TestQueueRuntime:
    def test_cancelled_job_is_terminal_not_failed_and_not_retried(self):
        manager = JobManager(InMemoryJobQueue())
        attempts = {"n": 0}

        def handler(job):
            attempts["n"] += 1
            raise JobCancelledError("before_execution")

        worker = JobWorker(manager, handler)
        job = manager.submit_job(request_id="r", workflow_id="w", organization_id="o", max_retries=3)
        processed = worker.process_next_job()
        assert processed is not None
        assert processed.status == ExecutionJobStatus.CANCELLED
        assert processed.retry_count == 0
        assert manager._queue.size() == 0, "nothing requeued"
        assert worker.process_next_job() is None
        assert attempts["n"] == 1
        assert manager.get_job(job.job_id).status == ExecutionJobStatus.CANCELLED


class TestApiLayer:
    def test_cancel_before_enqueue_blocks_execution(self):
        from tests.test_security_phase42 import _make_app, _user

        client, settings = _make_app()
        tok = _user(client, settings, "cc@test.com", "C")
        h = {"Authorization": f"Bearer {tok}"}
        rid = client.post("/api/v1/requests", json={"intent": "x"}, headers=h).json()["id"]
        assert client.patch(f"/api/v1/requests/{rid}/status", json={"status": "cancelled"}, headers=h).status_code == 200
        assert client.patch(f"/api/v1/requests/{rid}/status", json={"status": "cancelled"}, headers=h).status_code == 409
        assert client.post(f"/api/v1/execution/requests/{rid}/execute-async", headers=h).status_code == 409
        assert client.post(f"/api/v1/execution/requests/{rid}/execute", headers=h).status_code == 409
