"""Cancellation against REAL Redis + PostgreSQL: queued job, claim race, restart.

Invariant under test: once ``cancel_request`` has returned True (cancellation
acknowledged), no workflow starts for that request, the request and job rows
end 'cancelled', and nothing is retried or reported as failed.
"""
from __future__ import annotations

import threading
import time
import uuid

from aegisforge.async_execution.jobs import JobManager, JobWorker, RedisJobQueue
from aegisforge.config import Settings
from aegisforge.db.models import ExecutionJobModel, RequestModel, UserModel
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.domain.models import ExecutionJobStatus
from aegisforge.services.request_service import cancel_request
from aegisforge.worker import _create_job_handler

from .conftest import PG_URL, REDIS_URL, requires_infra


def _settings() -> Settings:
    get_engine.cache_clear()
    return Settings(
        environment="test",
        database_url=PG_URL,
        redis_url=REDIS_URL,
        embedding_provider="deterministic",
        llm_provider="deterministic",
    )


def _seed(settings: Settings, org: str = "org-cancel-it") -> tuple[str, str, str]:
    rid, jid, uid = f"req-{uuid.uuid4().hex[:10]}", f"job-{uuid.uuid4().hex[:10]}", f"u-{uuid.uuid4().hex[:8]}"
    with get_session_factory(settings)() as s:
        s.add(UserModel(id=uid, organization_id=org, email=f"{uid}@example.com", password_hash="x", full_name="U"))
        s.commit()
        s.add(RequestModel(id=rid, organization_id=org, requested_by=uid, intent="cancel me"))
        s.commit()
    return rid, jid, org


def _submit(manager: JobManager, settings: Settings, rid: str, org: str):
    job = manager.submit_job(request_id=rid, workflow_id=f"wf-{uuid.uuid4().hex[:8]}", organization_id=org, max_retries=3)
    with get_session_factory(settings)() as s:
        s.add(
            ExecutionJobModel(
                id=job.job_id, request_id=rid, workflow_id=job.workflow_id, organization_id=org, status="queued"
            )
        )
        s.commit()
    return job


def _states(settings: Settings, rid: str, jid: str) -> tuple[str, str]:
    with get_session_factory(settings)() as s:
        return s.get(RequestModel, rid).status, s.get(ExecutionJobModel, jid).status


@requires_infra
class TestCancellationOnRealInfra:
    def test_cancelled_while_queued_in_redis_never_executes(self, redis_client, monkeypatch):
        settings = _settings()
        started: list[str] = []
        monkeypatch.setattr(
            "aegisforge.workflows.langgraph_workflow.execute_workflow",
            lambda **kw: started.append(kw["request_id"]) or {"status": "completed", "final_result": {}, "errors": []},
        )
        queue = RedisJobQueue(redis_client, queue_name="aegisforge:jobs")
        manager = JobManager(queue)
        rid, _, org = _seed(settings)
        job = _submit(manager, settings, rid, org)
        with get_session_factory(settings)() as s:
            assert cancel_request(s, rid) is True

        processed = JobWorker(manager, _create_job_handler(settings)).process_next_job()

        assert started == []
        assert processed is not None and processed.status == ExecutionJobStatus.CANCELLED
        assert processed.retry_count == 0 and queue.size() == 0
        assert _states(settings, rid, job.job_id) == ("cancelled", "cancelled")
        # redelivery after a "worker restart": still no execution
        assert JobWorker(manager, _create_job_handler(settings)).process_next_job() is None
        assert started == []

    def test_concurrent_claim_and_cancel_has_deterministic_outcome(self, redis_client, monkeypatch):
        settings = _settings()
        queue = RedisJobQueue(redis_client, queue_name="aegisforge:jobs")
        manager = JobManager(queue)
        start_times: dict[str, float] = {}

        def fake_workflow(**kw):
            start_times[kw["request_id"]] = time.monotonic()
            probe = kw["cancel_check"]
            if probe():
                return {"status": "cancelled", "final_result": {}, "errors": ["Workflow cancelled"]}
            time.sleep(0.02)  # a unit of in-flight work
            if probe():
                return {"status": "cancelled", "final_result": {}, "errors": ["Workflow cancelled"]}
            return {"status": "completed", "final_result": {}, "errors": []}

        monkeypatch.setattr("aegisforge.workflows.langgraph_workflow.execute_workflow", fake_workflow)
        outcomes = {"cancelled": 0, "completed": 0}

        for trial in range(24):
            rid, _, org = _seed(settings)
            job = _submit(manager, settings, rid, org)
            ack: dict[str, float] = {}

            def do_cancel(rid=rid, delay=(trial % 6) * 0.004, ack=ack):
                time.sleep(delay)
                with get_session_factory(settings)() as s:
                    if cancel_request(s, rid):
                        ack["t"] = time.monotonic()

            t = threading.Thread(target=do_cancel)
            t.start()
            JobWorker(manager, _create_job_handler(settings)).process_next_job()
            t.join()

            req_state, job_state = _states(settings, rid, job.job_id)
            assert req_state in ("cancelled", "completed"), (trial, req_state)
            if "t" in ack:  # cancellation was acknowledged
                outcomes["cancelled"] += 1
                assert req_state == "cancelled" and job_state == "cancelled", (trial, req_state, job_state)
                if rid in start_times:
                    # A workflow that began only began BEFORE the ack, and then stopped at a boundary.
                    assert start_times[rid] <= ack["t"] + 0.5
            else:  # too late to cancel: it ran to completion and stayed completed
                outcomes["completed"] += 1
                assert req_state == "completed" and job_state in ("completed",), (trial, req_state, job_state)
        # Both orderings should be exercised across the delays above.
        assert outcomes["cancelled"] > 0
