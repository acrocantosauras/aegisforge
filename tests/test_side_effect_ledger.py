"""Side-effect safety: idempotency, duplicate protection, uncertainty and honest cancellation reporting."""
from __future__ import annotations

import json
from typing import Any

import pytest

from aegisforge.agents.base import AgentExecutionContext
from aegisforge.async_execution.jobs import JobCancelledError
from aegisforge.config import Settings
from aegisforge.db.base import Base
from aegisforge.db.models import ExecutionJobModel, RequestModel, SideEffectLedgerModel, UserModel
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.domain.models import ExecutionJob
from aegisforge.services.request_service import cancel_request
from aegisforge.tools.base import BaseTool, ToolDefinition
from aegisforge.tools.circuit_breaker import ToolCircuitBreaker
from aegisforge.tools.health import ToolHealthTracker
from aegisforge.tools.registry import ToolRegistry
from aegisforge.tools.side_effects import (
    PROCEED,
    REPLAY,
    UNCERTAIN,
    SideEffectLedger,
    compute_key,
    describe_side_effects,
)
from aegisforge.worker import _create_job_handler


@pytest.fixture()
def env(tmp_path):
    settings = Settings(_env_file=None, environment="test", database_url=f"sqlite:///{tmp_path / 'led.db'}", secret_key="x" * 40)
    get_engine.cache_clear()
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    return settings, SideEffectLedger(get_session_factory(settings))


class Mailer(BaseTool):
    """A side-effecting tool whose behaviour is scripted."""

    def __init__(self, behaviour: str = "ok", read_only: bool = False) -> None:
        super().__init__(ToolDefinition(name="mail.send", description="send", read_only=read_only,
                                        external_side_effect=not read_only, permission_requirements=[]))
        self.calls = 0
        self.behaviour = behaviour

    def _execute(self, input_data: dict[str, Any], context: Any | None = None) -> dict[str, Any]:
        self.calls += 1
        if self.behaviour == "timeout":
            raise TimeoutError("upstream timeout")
        if self.behaviour == "error":
            raise RuntimeError("smtp refused")
        return {"message_id": f"m-{self.calls}", "to": input_data.get("to")}


def _registry(tool, ledger):
    reg = ToolRegistry(health_tracker=ToolHealthTracker(), circuit_breaker=ToolCircuitBreaker(), side_effect_ledger=ledger)
    reg.register(tool)
    return reg


def _ctx(task="t1", org="org-1", request="req-1", workflow="wf-1"):
    return AgentExecutionContext(request_id=request, workflow_id=workflow, task_id=task, organization_id=org, user_id="u")


ARGS = {"to": "a@example.com", "subject": "hello"}


def test_retry_of_the_same_task_replays_instead_of_repeating_the_effect(env):
    _, ledger = env
    tool = Mailer()
    reg = _registry(tool, ledger)
    first = reg.execute("mail.send", ARGS, None, context=_ctx())
    again = reg.execute("mail.send", ARGS, None, context=_ctx())  # retry / resume / redelivery
    assert first.status == "completed" and again.status == "completed"
    assert tool.calls == 1, "the side effect must happen once"
    assert again.output == first.output


def test_different_task_org_or_arguments_are_separate_operations(env):
    _, ledger = env
    tool = Mailer()
    reg = _registry(tool, ledger)
    reg.execute("mail.send", ARGS, None, context=_ctx(task="t1"))
    reg.execute("mail.send", ARGS, None, context=_ctx(task="t2"))
    reg.execute("mail.send", ARGS, None, context=_ctx(org="org-2"))
    reg.execute("mail.send", {**ARGS, "subject": "other"}, None, context=_ctx())
    assert tool.calls == 4


def test_timeout_leaves_outcome_unknown_and_is_never_retried_automatically(env):
    _, ledger = env
    tool = Mailer("timeout")
    reg = _registry(tool, ledger)
    first = reg.execute("mail.send", ARGS, None, context=_ctx())
    assert first.status == "timeout"
    retry = reg.execute("mail.send", ARGS, None, context=_ctx())
    assert retry.status == "failed" and "side_effect_uncertain" in retry.error
    assert retry.output == {"side_effect_status": "unknown"}
    assert tool.calls == 1, "an ambiguous outcome must not be repeated"


def test_clean_failure_may_be_retried_and_then_replays(env):
    _, ledger = env
    tool = Mailer("error")
    reg = _registry(tool, ledger)
    assert reg.execute("mail.send", ARGS, None, context=_ctx()).status == "failed"
    tool.behaviour = "ok"
    ok = reg.execute("mail.send", ARGS, None, context=_ctx())
    assert ok.status == "completed" and tool.calls == 2
    reg.execute("mail.send", ARGS, None, context=_ctx())
    assert tool.calls == 2
    row = ledger._session_factory().query(SideEffectLedgerModel).one()
    assert (row.status, row.attempts) == ("succeeded", 2)


def test_worker_crash_mid_call_is_treated_as_unknown_and_operator_can_resolve(env):
    settings, ledger = env
    key = compute_key(organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1", tool_name="mail.send", input_data=ARGS)
    # a previous process claimed the key and died before recording an outcome
    assert ledger.begin(key=key, organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1",
                        tool_name="mail.send", input_data=ARGS).action == PROCEED
    fresh_ledger = SideEffectLedger(get_session_factory(settings))  # "restarted" worker
    tool = Mailer()
    reg = _registry(tool, fresh_ledger)
    blocked = reg.execute("mail.send", ARGS, None, context=_ctx())
    assert "side_effect_uncertain" in blocked.error and tool.calls == 0
    assert fresh_ledger.resolve(key, "failed", note="checked mailbox: nothing sent") is True
    assert reg.execute("mail.send", ARGS, None, context=_ctx()).status == "completed" and tool.calls == 1
    with pytest.raises(ValueError):
        fresh_ledger.resolve(key, "maybe")


def test_resolving_as_succeeded_replays_without_running(env):
    _, ledger = env
    key = compute_key(organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1", tool_name="mail.send", input_data=ARGS)
    ledger.begin(key=key, organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1", tool_name="mail.send", input_data=ARGS)
    ledger.unknown(key, "timeout")
    assert ledger.begin(key=key, organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1",
                        tool_name="mail.send", input_data=ARGS).action == UNCERTAIN
    assert ledger.resolve(key, "succeeded", note="confirmed delivered") is True
    d = ledger.begin(key=key, organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1", tool_name="mail.send", input_data=ARGS)
    assert d.action == REPLAY


def test_read_only_tools_are_not_tracked(env):
    _, ledger = env
    tool = Mailer(read_only=True)
    reg = _registry(tool, ledger)
    for _ in range(3):
        reg.execute("mail.send", ARGS, None, context=_ctx())
    assert tool.calls == 3
    assert ledger._session_factory().query(SideEffectLedgerModel).count() == 0


def test_side_effecting_tool_without_identifying_context_is_blocked_not_run(env):
    _, ledger = env
    tool = Mailer()
    res = _registry(tool, ledger).execute("mail.send", ARGS, None, context=None)
    assert res.status == "failed" and "side_effect_blocked" in res.error and tool.calls == 0


def test_ledger_outage_fails_closed(env):
    def broken():
        raise RuntimeError("db down")

    tool = Mailer()
    res = _registry(tool, SideEffectLedger(broken)).execute("mail.send", ARGS, None, context=_ctx())
    assert res.status == "failed" and "NOT attempted" in res.error and tool.calls == 0


def test_idempotency_key_is_exposed_to_the_tool_and_arguments_are_not_stored(env):
    _, ledger = env
    seen: dict[str, Any] = {}

    class Spy(Mailer):
        def _execute(self, input_data, context=None):
            seen["key"] = (context.metadata or {}).get("idempotency_key")
            return super()._execute(input_data, context)

    reg = _registry(Spy(), ledger)
    reg.execute("mail.send", {"to": "secret-recipient@example.com", "body": "TOP SECRET BODY"}, None, context=_ctx())
    row = ledger._session_factory().query(SideEffectLedgerModel).one()
    assert seen["key"] == row.idempotency_key and len(seen["key"]) == 64
    stored = json.dumps({a.key: str(getattr(row, a.key)) for a in row.__mapper__.column_attrs})
    assert "TOP SECRET BODY" not in stored, "tool INPUT must only be stored as a hash"
    assert row.args_hash and len(row.args_hash) == 64


def test_cancellation_report_is_honest_about_effects_that_may_have_happened():
    assert describe_side_effects([]) == "No side-effecting operations had been started."
    text = describe_side_effects([
        {"tool": "mail.send", "status": "succeeded", "task_id": "t1", "attempts": 1},
        {"tool": "crm.update", "status": "started", "task_id": "t2", "attempts": 1},
        {"tool": "pay.refund", "status": "unknown", "task_id": "t3", "attempts": 1},
    ])
    assert "NOT rolled back" in text and "completed" in text and "UNKNOWN" in text
    assert "cancelled the" not in text.lower() and "undone" not in text.lower()


def test_worker_cancellation_records_started_side_effects_in_job_error_and_audit(env):
    settings, ledger = env
    with get_session_factory(settings)() as s:
        s.add(UserModel(id="u1", organization_id="org-1", email="c@example.com", password_hash="x", full_name="C"))
        s.add(RequestModel(id="req-1", organization_id="org-1", requested_by="u1", intent="x"))
        s.add(ExecutionJobModel(id="job-1", request_id="req-1", workflow_id="wf-1", organization_id="org-1", status="running"))
        s.commit()
    key = compute_key(organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1", tool_name="mail.send", input_data=ARGS)
    ledger.begin(key=key, organization_id="org-1", request_id="req-1", workflow_id="wf-1", task_id="t1", tool_name="mail.send", input_data=ARGS)
    with get_session_factory(settings)() as s:
        assert cancel_request(s, "req-1")
    job = ExecutionJob(job_id="job-1", request_id="req-1", workflow_id="wf-1", organization_id="org-1")
    with pytest.raises(JobCancelledError):
        _create_job_handler(settings)(job)
    with get_session_factory(settings)() as s:
        err = s.get(ExecutionJobModel, "job-1").error_json
        from aegisforge.db.models import AuditEventModel

        ev = s.query(AuditEventModel).filter(AuditEventModel.action == "workflow.cancelled").one()
        meta = json.loads(ev.event_metadata)
    assert "UNKNOWN" in err and "NOT rolled back" in err
    assert meta["side_effects"][0]["tool"] == "mail.send" and meta["side_effects"][0]["status"] == "started"
