"""Durable ledger for side-effecting tool calls (idempotency + duplicate protection).

Problem: workflows give at-least-once execution.  A retry, a worker crash and
resume, or a redelivered job re-runs the agent and therefore its tool calls.  For
a read-only tool that is harmless; for a tool with an external side effect (send,
create, delete, pay...) it can duplicate the effect.

Mechanism: before a side-effecting tool runs, the registry claims an idempotency
key in this ledger (unique constraint, so concurrent claimants cannot both win):

    key = sha256(organization | request | workflow | task | tool | canonical(args))

The key is stable across retries/resumes of the SAME task and different between
tasks or tenants.  Outcomes:

    no row                       -> PROCEED   (claim recorded as ``started``)
    status ``succeeded``         -> REPLAY    (recorded result returned, tool NOT run again)
    status ``failed``            -> PROCEED   (the tool reported a clean failure; retried, attempts counted)
    status ``started``/``unknown``-> UNCERTAIN (a previous attempt may have taken effect; NOT run again)

``started`` rows that never completed (worker crash mid-call) and timeouts are
``unknown`` outcomes: the system cannot know whether the external effect happened,
so it refuses to blindly repeat it and says so.  An operator resolves such rows with
``resolve()`` after checking the external system.

What this does NOT do: it cannot make an external system idempotent, cannot undo an
effect, and cannot interrupt a call already in flight.  If the downstream API
supports idempotency keys, ``idempotency_key`` is exposed on the tool context so the
tool can pass it through.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from aegisforge.db.models import SideEffectLedgerModel

logger = logging.getLogger(__name__)

PROCEED = "proceed"
REPLAY = "replay"
UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class LedgerDecision:
    action: str  # proceed | replay | uncertain
    key: str
    result: dict[str, Any] | None = None
    previous_status: str = ""
    attempts: int = 1


def compute_key(*, organization_id: str, request_id: str, workflow_id: str, task_id: str, tool_name: str,
                input_data: dict[str, Any]) -> str:
    canonical = json.dumps(input_data, sort_keys=True, separators=(",", ":"), default=str)
    material = f"{organization_id}|{request_id}|{workflow_id}|{task_id}|{tool_name}|{canonical}"
    return hashlib.sha256(material.encode()).hexdigest()


def args_hash(input_data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(input_data, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


class SideEffectLedger:
    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    # ---------------------------------------------------------------- claim
    def begin(self, *, key: str, organization_id: str, request_id: str, workflow_id: str, task_id: str,
              tool_name: str, input_data: dict[str, Any]) -> LedgerDecision:
        session = self._session_factory()
        try:
            now = datetime.now(UTC)
            session.add(SideEffectLedgerModel(
                id=str(uuid.uuid4()), idempotency_key=key, organization_id=organization_id, request_id=request_id,
                workflow_id=workflow_id, task_id=task_id, tool_name=tool_name, args_hash=args_hash(input_data),
                status="started", attempts=1, created_at=now, updated_at=now,
            ))
            try:
                session.commit()
                return LedgerDecision(PROCEED, key)
            except IntegrityError:
                session.rollback()  # somebody already holds this key
            row = session.query(SideEffectLedgerModel).filter(SideEffectLedgerModel.idempotency_key == key).one()
            status = row.status
            if status == "succeeded":
                return LedgerDecision(REPLAY, key, json.loads(row.result_json or "{}"), status, row.attempts)
            if status == "failed":
                # Clean failure: claim it again for a retry, atomically (only one retrier wins).
                updated = session.query(SideEffectLedgerModel).filter(
                    SideEffectLedgerModel.idempotency_key == key, SideEffectLedgerModel.status == "failed"
                ).update({"status": "started", "attempts": row.attempts + 1, "updated_at": datetime.now(UTC)},
                         synchronize_session=False)
                session.commit()
                if updated:
                    return LedgerDecision(PROCEED, key, previous_status="failed", attempts=row.attempts + 1)
                row = session.query(SideEffectLedgerModel).filter(SideEffectLedgerModel.idempotency_key == key).one()
                status = row.status
                if status == "succeeded":
                    return LedgerDecision(REPLAY, key, json.loads(row.result_json or "{}"), status, row.attempts)
            return LedgerDecision(UNCERTAIN, key, previous_status=status, attempts=row.attempts)
        finally:
            session.close()

    # ------------------------------------------------------------- outcomes
    def _set(self, key: str, **values: Any) -> None:
        session = self._session_factory()
        try:
            session.query(SideEffectLedgerModel).filter(SideEffectLedgerModel.idempotency_key == key).update(
                {**values, "updated_at": datetime.now(UTC)}, synchronize_session=False)
            session.commit()
        finally:
            session.close()

    def succeeded(self, key: str, result: dict[str, Any]) -> None:
        self._set(key, status="succeeded", result_json=json.dumps(result, default=str), error="")

    def failed(self, key: str, error: str) -> None:
        """The tool reported a clean failure (assumed NOT applied): a retry may run again."""
        self._set(key, status="failed", error=error[:500])

    def unknown(self, key: str, reason: str) -> None:
        """Outcome cannot be known (timeout): never re-run automatically."""
        self._set(key, status="unknown", error=reason[:500])

    def resolve(self, key: str, outcome: str, note: str = "") -> bool:
        """Operator decision after checking the external system: 'succeeded' or 'failed'."""
        if outcome not in ("succeeded", "failed"):
            raise ValueError("outcome must be 'succeeded' or 'failed'")
        session = self._session_factory()
        try:
            n = session.query(SideEffectLedgerModel).filter(
                SideEffectLedgerModel.idempotency_key == key,
                SideEffectLedgerModel.status.in_(("started", "unknown")),
            ).update({"status": outcome, "error": f"resolved by operator: {note}"[:500],
                      "updated_at": datetime.now(UTC)}, synchronize_session=False)
            session.commit()
            return bool(n)
        finally:
            session.close()

    # -------------------------------------------------------------- reporting
    def summary_for_request(self, request_id: str, organization_id: str) -> list[dict[str, Any]]:
        """Side-effecting operations recorded for a request (for cancellation/audit reporting)."""
        session = self._session_factory()
        try:
            rows = session.query(SideEffectLedgerModel).filter(
                SideEffectLedgerModel.request_id == request_id,
                SideEffectLedgerModel.organization_id == organization_id,
            ).order_by(SideEffectLedgerModel.created_at).all()
            return [{"tool": r.tool_name, "task_id": r.task_id, "status": r.status, "attempts": r.attempts} for r in rows]
        finally:
            session.close()


def describe_side_effects(entries: list[dict[str, Any]]) -> str:
    """Honest, human-readable statement about effects at the time of cancellation."""
    if not entries:
        return "No side-effecting operations had been started."
    parts = []
    for e in entries:
        meaning = {
            "succeeded": "completed",
            "started": "started and its outcome is UNKNOWN",
            "unknown": "outcome UNKNOWN",
            "failed": "failed before taking effect",
        }.get(e["status"], e["status"])
        parts.append(f"{e['tool']} ({meaning})")
    return (
        f"{len(entries)} side-effecting operation(s) had already started and were NOT rolled back: "
        + "; ".join(parts)
        + ". Cancellation does not undo external effects; verify them in the external system."
    )


# Process-wide default, configured once by the API/worker at startup.
_default_ledger: SideEffectLedger | None = None


def configure_default_ledger(session_factory: Any) -> SideEffectLedger:
    global _default_ledger
    _default_ledger = SideEffectLedger(session_factory)
    return _default_ledger


def get_default_ledger() -> SideEffectLedger | None:
    return _default_ledger


def reset_default_ledger() -> None:
    global _default_ledger
    _default_ledger = None
