"""Duplicate-delivery protection on real PostgreSQL: one side effect per idempotency key."""
from __future__ import annotations

import threading
import time
import uuid

from aegisforge.agents.base import AgentExecutionContext
from aegisforge.db.models import SideEffectLedgerModel
from aegisforge.tools.base import BaseTool, ToolDefinition
from aegisforge.tools.circuit_breaker import ToolCircuitBreaker
from aegisforge.tools.health import ToolHealthTracker
from aegisforge.tools.registry import ToolRegistry
from aegisforge.tools.side_effects import SideEffectLedger

from .conftest import requires_infra


class SlowSender(BaseTool):
    def __init__(self) -> None:
        super().__init__(ToolDefinition(name="mail.send", description="x", read_only=False, external_side_effect=True))
        self.calls = 0
        self._lock = threading.Lock()

    def _execute(self, input_data, context=None):
        with self._lock:
            self.calls += 1
        time.sleep(0.15)  # long enough for the other threads to collide with the in-flight claim
        return {"ok": True}


def _registry(tool, ledger):
    reg = ToolRegistry(health_tracker=ToolHealthTracker(), circuit_breaker=ToolCircuitBreaker(), side_effect_ledger=ledger)
    reg.register(tool)
    return reg


@requires_infra
class TestSideEffectLedgerOnPostgres:
    def test_concurrent_duplicate_deliveries_execute_exactly_once(self, pg_session_factory):
        ledger = SideEffectLedger(pg_session_factory)
        tool = SlowSender()
        reg = _registry(tool, ledger)
        ctx = AgentExecutionContext(request_id=f"req-{uuid.uuid4().hex[:8]}", workflow_id="wf", task_id="t1", organization_id="org-led")
        results: list[str] = []
        barrier = threading.Barrier(8)

        def attempt():
            barrier.wait()
            r = reg.execute("mail.send", {"to": "a@example.com"}, None, context=ctx)
            results.append("ran" if r.status == "completed" and r.error is None else r.error or r.status)

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        assert tool.calls == 1, f"side effect ran {tool.calls} times"
        # the winner completes; every loser either replays the recorded result or reports the in-flight/unknown state
        assert sum(1 for r in results if r == "ran") >= 1
        assert all(r == "ran" or "side_effect_uncertain" in r for r in results), results
        # after the winner finished, any later duplicate is a clean replay
        assert reg.execute("mail.send", {"to": "a@example.com"}, None, context=ctx).status == "completed"
        assert tool.calls == 1
        with pg_session_factory() as s:
            rows = s.query(SideEffectLedgerModel).filter(SideEffectLedgerModel.request_id == ctx.request_id).all()
            assert len(rows) == 1 and rows[0].status == "succeeded"

    def test_ledger_rows_are_tenant_scoped_in_summaries(self, pg_session_factory):
        ledger = SideEffectLedger(pg_session_factory)
        reg = _registry(SlowSender(), ledger)
        rid = f"req-{uuid.uuid4().hex[:8]}"
        reg.execute("mail.send", {"x": 1}, None, context=AgentExecutionContext(request_id=rid, task_id="t", organization_id="org-a"))
        assert len(ledger.summary_for_request(rid, "org-a")) == 1
        assert ledger.summary_for_request(rid, "org-b") == []
