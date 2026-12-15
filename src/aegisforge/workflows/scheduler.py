"""Dependency-aware, bounded-concurrency multi-agent scheduler.

Phase 5 core: turns a validated ``ExecutionPlan`` into an executed run where:

- tasks with satisfied dependencies run concurrently (bounded by config),
- results between tasks pass through validated references only,
- per-task timeout + retry configuration is honored,
- partial failures follow per-task policies (never silently ignored),
- the whole run is observable (per-task records, parallelism metrics) and
  checkpoint-friendly (state is JSON-serializable and resumable).

The scheduler is deterministic about *scheduling* (topological waves) while
still allowing real concurrency for network-bound agents.  It never creates
unbounded worker threads: concurrency is capped by ``ExecutionConfig``.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from dataclasses import dataclass, field
from typing import Any, ClassVar

from aegisforge.agents.analysis_agent import AnalysisAgent
from aegisforge.agents.base import AgentExecutionContext, BaseAgent, PermissionSpec
from aegisforge.agents.rag_agent import RAGAgent
from aegisforge.agents.research_agent import ResearchAgent
from aegisforge.agents.synthesis_agent import SynthesisAgent
from aegisforge.domain.models import (
    AgentExecutionStatus,
    AgentResult,
    AgentType,
    ExecutionPlan,
    ExecutionPlanTask,
    ExecutionRunSummary,
    RequestStatus,
    TaskExecutionRecord,
    TaskFailurePolicy,
)
from aegisforge.observability.metrics import (
    record_agent_execution,
    record_task_concurrency,
    record_task_execution,
    record_task_retry,
    record_workflow_task_checkpoint,
    record_workflow_tasks_skipped_on_resume,
)
from aegisforge.observability.otel import bind_context
from aegisforge.tools.knowledge_tool import KnowledgeSearchTool
from aegisforge.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# Agent types this platform can actually execute in a multi-agent run.
IMPLEMENTED_AGENT_TYPES = {
    AgentType.RESEARCH,
    AgentType.RAG,
    AgentType.ANALYSIS,
    AgentType.SYNTHESIS,
}


@dataclass
class ExecutionConfig:
    """Boundaries for a multi-agent run."""

    max_concurrency: int = 4
    default_task_timeout_seconds: int = 120
    default_max_retries: int = 2
    approval_required_risk_levels: set[str] = field(
        default_factory=lambda: {"high", "critical"}
    )


class PlanValidationResult:
    """Outcome of plan validation for execution."""

    def __init__(self, valid: bool, errors: list[str]) -> None:
        self.valid = valid
        self.errors = errors


def validate_execution_plan(plan: ExecutionPlan) -> PlanValidationResult:
    """Validate that a plan can be scheduled safely.

    All LLM-generated plans are untrusted input; this validation runs again
    immediately before execution regardless of planner-side checks.
    """
    errors: list[str] = []
    if plan is None:
        return PlanValidationResult(False, ["Execution plan is missing"])
    if not plan.plan_id:
        errors.append("Plan is missing plan_id")
    if not plan.tasks:
        errors.append("Plan contains no tasks")

    task_ids: set[str] = set()
    for task in plan.tasks:
        if not task.task_id:
            errors.append("A task is missing task_id")
            continue
        if task.task_id in task_ids:
            errors.append(f"Duplicate task_id: {task.task_id}")
        task_ids.add(task.task_id)

        if task.assigned_agent_type not in IMPLEMENTED_AGENT_TYPES:
            errors.append(
                f"Task {task.task_id} references agent type "
                f"'{task.assigned_agent_type.value}' which is not available for execution"
            )
        # Input references must point at *declared* dependencies only.
        for field_name, ref in (task.input_references or {}).items():
            dep_id = ref.split(".", 1)[0]
            if dep_id not in task.dependencies:
                errors.append(
                    f"Task {task.task_id} field '{field_name}' references '{dep_id}' "
                    "which is not a declared dependency"
                )
        if task.failure_policy == TaskFailurePolicy.RETRY_FAILED_TASK and task.max_retries < 1:
            errors.append(
                f"Task {task.task_id} declares retry policy but max_retries is 0"
            )

    for task in plan.tasks:
        for dep in task.dependencies:
            if dep not in task_ids:
                errors.append(
                    f"Task {task.task_id} references unknown dependency '{dep}'"
                )

    # Cycle detection (topological DFS).
    graph: dict[str, list[str]] = {t.task_id: t.dependencies for t in plan.tasks}
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(tid: str) -> bool:
        if tid in visiting:
            return True
        if tid in visited:
            return False
        visiting.add(tid)
        for dep in graph.get(tid, []):
            if _visit(dep):
                return True
        visiting.discard(tid)
        visited.add(tid)
        return False

    for tid in graph:
        if _visit(tid):
            errors.append("Circular dependency detected in execution plan")
            break

    return PlanValidationResult(valid=not errors, errors=errors)


class TaskRunError(Exception):
    """Raised when a task cannot be produced by the configured agent factory."""


class AgentFactory:
    """Builds agents for the implemented agent types.

    A single shared ToolRegistry is used for research-style tasks so that
    MCP-discovered tools (registered by the caller) remain available.
    """

    def __init__(
        self,
        retrieval_service: Any = None,
        model_provider: Any = None,
        tool_registry: ToolRegistry | None = None,
    ) -> None:
        self._retrieval_service = retrieval_service
        self._model_provider = model_provider
        self._registry = tool_registry or self._build_default_registry()

    @staticmethod
    def _build_default_registry() -> ToolRegistry:
        registry = ToolRegistry()
        try:
            registry.register(KnowledgeSearchTool())
        except ValueError:
            pass  # already registered
        return registry

    def build(self, task: ExecutionPlanTask, run_id: str) -> BaseAgent:
        agent_type = task.assigned_agent_type
        if agent_type == AgentType.RESEARCH:
            return ResearchAgent(registry=self._registry)
        if agent_type == AgentType.RAG:
            if self._retrieval_service is None:
                raise TaskRunError(
                    f"Task {task.task_id}: RAG agent requires a retrieval service"
                )
            return RAGAgent(retrieval_service=self._retrieval_service)
        if agent_type == AgentType.ANALYSIS:
            return AnalysisAgent()
        if agent_type == AgentType.SYNTHESIS:
            from aegisforge.config import get_settings

            use_model = bool(get_settings().synthesis_llm_enabled)
            return SynthesisAgent(model_provider=self._model_provider if use_model else None)
        raise TaskRunError(
            f"Task {task.task_id}: no execution implementation for agent type "
            f"'{agent_type.value}'"
        )

    @property
    def registry(self) -> ToolRegistry:
        return self._registry


def _pick_path(source: dict[str, Any], path: str) -> Any:
    """Resolve a dotted path inside a result dict."""
    current: Any = source
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _evidence_items_from(record: Any, dep_id: str) -> list[dict[str, Any]]:
    """Expand one completed dependency into evidence items for analysis.

    A dependency that produced *structured, per-source evidence* (a RAG
    citation, a tool result) contributes one item per source, each carrying its
    own provenance and the retriever's relevance score.  Analysis agents then
    reason over individual sources, which is what makes source-level conflict
    detection meaningful instead of comparing two opaque blobs.

    Dependencies without structured evidence (a summary-only task) contribute a
    single item built from their answer, preserving the previous behaviour.
    """
    base: dict[str, Any] = {
        "task_id": dep_id,
        "agent": record.agent_type,
    }

    items: list[dict[str, Any]] = []
    for entry in record.evidence or []:
        if not isinstance(entry, dict):
            continue
        content = entry.get("content") or entry.get("snippet") or entry.get("summary")
        if not content or not str(content).strip():
            continue
        item = {
            **base,
            "content": str(content),
            "summary": str(entry.get("summary", "") or "") or None,
            "source": str(
                entry.get("source")
                or entry.get("document_id")
                or entry.get("chunk_id")
                or record.task_id
            ),
            "chunk_id": str(entry.get("chunk_id", "") or ""),
        }
        # Prefer the retriever/tool's own relevance score over the analysis
        # agent's crude token-overlap heuristic when one was reported.
        score = entry.get("score", entry.get("relevance"))
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            item["relevance"] = float(score)
        items.append(item)

    if items:
        return items

    return [
        {
            **base,
            "content": record.output.get("answer", record.summary),
            "summary": record.summary,
            "source": _pick_path(record.output, "source")
            or _pick_path(record.output, "query")
            or record.task_id,
        }
    ]


class TaskInputResolver:
    """Resolves a task's effective input from completed dependency outputs.

    Two special input fields are supported for inter-agent data passing:

    - ``evidence_from: [dep_task_id, ...]`` — expands each completed
      dependency's result into evidence items (content + source + task_id).
      Dependencies that produced per-source evidence (e.g. RAG citations)
      contribute one item per source so analysis can detect conflicts between
      individual sources; summary-only dependencies contribute one item.
    - ``agent_outputs_from: [dep_task_id, ...]`` — expands completed dependency
      records into serialized agent-output views for the synthesis agent.

    References declared in ``input_references`` must point at declared
    dependencies (validated earlier).  Missing/incomplete dependencies are
    reported back to the caller — never silently defaulted for FAIL_FAST plans.
    """

    @staticmethod
    def resolve(
        task: ExecutionPlanTask,
        records: dict[str, TaskExecutionRecord],
    ) -> tuple[dict[str, Any], list[str]]:
        input_data: dict[str, Any] = dict(task.input_data)
        warnings: list[str] = []

        for field_name, ref in (task.input_references or {}).items():
            dep_id, _, path = ref.partition(".")
            if dep_id not in task.dependencies:
                warnings.append(f"Field '{field_name}' references non-dependency '{dep_id}'")
                continue
            record = records.get(dep_id)
            if record is None or record.status != AgentExecutionStatus.COMPLETED:
                warnings.append(
                    f"Field '{field_name}' requires dependency '{dep_id}' which "
                    f"did not complete (status={record.status.value if record else 'missing'})"
                )
                input_data[field_name] = None
                continue
            value = _pick_path(record.output, path or "answer")
            if value is None:
                warnings.append(
                    f"Field '{field_name}' references '{ref}' but the dependency "
                    "output has no such value"
                )
                input_data[field_name] = None
            else:
                input_data[field_name] = value

        evidence_from = input_data.pop("evidence_from", None)
        if evidence_from:
            evidence: list[dict[str, Any]] = []
            for dep_id in evidence_from:
                record = records.get(dep_id)
                if record is None or record.status != AgentExecutionStatus.COMPLETED:
                    warnings.append(f"Evidence task '{dep_id}' did not complete")
                    continue
                evidence.extend(_evidence_items_from(record, dep_id))
            input_data["evidence"] = evidence

        agent_outputs_from = input_data.pop("agent_outputs_from", None)
        if agent_outputs_from:
            outputs: list[dict[str, Any]] = []
            for dep_id in agent_outputs_from:
                record = records.get(dep_id)
                if record is None or record.status != AgentExecutionStatus.COMPLETED:
                    outputs.append(
                        {
                            "task_id": dep_id,
                            "agent": record.agent_type if record else "unknown",
                            "status": record.status.value if record else "missing",
                            "errors": record.errors if record else ["Dependency did not run"],
                        }
                    )
                    continue
                outputs.append(
                    {
                        "task_id": dep_id,
                        "agent": record.agent_type,
                        "status": record.status.value,
                        "summary": record.summary,
                        "result": record.output,
                        "evidence": record.evidence,
                    }
                )
            input_data["agent_outputs"] = outputs

        return input_data, warnings


def _critical_path_ms(
    tasks: list[ExecutionPlanTask],
    records: dict[str, TaskExecutionRecord],
) -> int:
    """Longest dependency chain duration using per-task durations."""
    task_map = {t.task_id: t for t in tasks}
    best: dict[str, int] = {}

    def _finish(tid: str) -> int:
        if tid in best:
            return best[tid]
        record = records.get(tid)
        duration = record.duration_ms or 0 if record is not None else 0
        task = task_map.get(tid)
        deps = task.dependencies if task is not None else []
        dep_finish = max((_finish(d) for d in deps), default=0)
        best[tid] = dep_finish + (duration or 0)
        return best[tid]

    return max((_finish(t.task_id) for t in tasks), default=0)


class RunOutcome:
    """Result of a multi-agent run."""

    def __init__(
        self,
        records: dict[str, TaskExecutionRecord],
        summary: ExecutionRunSummary,
        status: RequestStatus,
        errors: list[str],
        approval_task_id: str = "",
        approval_id: str = "",
    ) -> None:
        self.records = records
        self.summary = summary
        self.status = status
        self.errors = errors
        self.approval_task_id = approval_task_id
        self.approval_id = approval_id

    @property
    def record_dicts(self) -> dict[str, dict[str, Any]]:
        """JSON-mode dicts so enums become plain strings in state/DB."""
        return {tid: rec.model_dump(mode="json") for tid, rec in self.records.items()}

    @property
    def failed_task_ids(self) -> list[str]:
        return [
            tid
            for tid, rec in self.records.items()
            if rec.status
            in (AgentExecutionStatus.FAILED, AgentExecutionStatus.TIMEOUT, AgentExecutionStatus.DENIED)
        ]

    @property
    def completed_task_ids(self) -> list[str]:
        return [
            tid
            for tid, rec in self.records.items()
            if rec.status == AgentExecutionStatus.COMPLETED
        ]


class MultiAgentExecutor:
    """Executes an ExecutionPlan with dependency-aware scheduling."""

    def __init__(
        self,
        config: ExecutionConfig | None = None,
        agent_factory: AgentFactory | None = None,
        approval_service: Any | None = None,
        checkpoint_callback: Callable[[dict[str, Any]], None] | None = None,
        audit_callback: Callable[[str, str, dict[str, Any]], None] | None = None,
        tracer: Any | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        self._cancel_check = cancel_check
        self._config = config or ExecutionConfig()
        self._agent_factory = agent_factory
        self._approval_service = approval_service
        self._checkpoint_callback = checkpoint_callback
        self._audit_callback = audit_callback
        self._tracer = tracer

    def _cancelled(self) -> bool:
        """True when the owning request was cancelled.

        Fail-open by design: if the cancellation source itself is unreachable
        (e.g. database outage) execution is not silently aborted here; the same
        outage fails the run through the normal error paths.
        """
        if self._cancel_check is None:
            return False
        try:
            return bool(self._cancel_check())
        except Exception:
            logger.warning("Cancellation check failed; continuing", exc_info=True)
            return False

    def _cancelled_outcome(self, plan, records, errors, wave_count, max_in_flight, start):
        errors.append("Workflow cancelled")
        summary = self._summarize(plan, records, wave_count, max_in_flight, start)
        return RunOutcome(records=records, summary=summary, status=RequestStatus.CANCELLED, errors=errors)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute(
        self,
        plan: ExecutionPlan,
        *,
        request_id: str,
        workflow_id: str,
        organization_id: str = "",
        user_id: str = "",
        intent: str = "",
        job_id: str = "",
        preexisting_records: dict[str, dict[str, Any]] | None = None,
        approved_task_ids: set[str] | None = None,
    ) -> RunOutcome:
        """Execute a plan. ``preexisting_records`` allows idempotent resume."""
        validation = validate_execution_plan(plan)
        if not validation.valid:
            return RunOutcome(
                records={},
                summary=ExecutionRunSummary(),
                status=RequestStatus.FAILED,
                errors=[f"Invalid execution plan: {'; '.join(validation.errors)}"],
            )

        records: dict[str, TaskExecutionRecord] = {
            tid: TaskExecutionRecord(**rec)
            for tid, rec in (preexisting_records or {}).items()
        }
        start = time.monotonic()
        errors: list[str] = []
        wave_count = 0
        max_in_flight = 0

        # Phase 6E: count tasks restored from a durable checkpoint that will
        # not be re-executed (at-least-once resume observability).
        for tid, rec in records.items():
            if rec.status != AgentExecutionStatus.PENDING:
                try:
                    record_workflow_tasks_skipped_on_resume(rec.status.value)
                except Exception:  # noqa: S110 - observability must never break execution
                    pass

        # Seed records for tasks that have not run yet.
        for task in plan.tasks:
            if task.task_id not in records:
                records[task.task_id] = TaskExecutionRecord(
                    task_id=task.task_id,
                    description=task.description,
                    agent_type=task.assigned_agent_type.value,
                    status=AgentExecutionStatus.PENDING,
                    dependencies=list(task.dependencies),
                    max_retries=task.max_retries,
                    timeout_seconds=task.timeout_seconds,
                    failure_policy=task.failure_policy,
                )

        def _truly_terminal(tid: str) -> bool:
            rec = records.get(tid)
            return rec is not None and rec.status != AgentExecutionStatus.PENDING

        while True:
            # Cancellation boundary 1: before scheduling any further work.
            if self._cancelled():
                return self._cancelled_outcome(plan, records, errors, wave_count, max_in_flight, start)
            pending = [
                t for t in plan.tasks if not _truly_terminal(t.task_id)
            ]
            if not pending:
                break

            # Tasks whose dependencies have all finished (terminal, incl failed).
            runnable: list[ExecutionPlanTask] = []
            blocked: list[ExecutionPlanTask] = []
            for task in pending:
                deps_done = all(_truly_terminal(d) for d in task.dependencies)
                if not deps_done:
                    continue
                deps_failed = [
                    d for d in task.dependencies
                    if records.get(d)
                    and records[d].status
                    in (AgentExecutionStatus.FAILED, AgentExecutionStatus.TIMEOUT, AgentExecutionStatus.DENIED)
                ]
                if deps_failed:
                    if task.failure_policy in (
                        TaskFailurePolicy.REQUIRE_ALL_DEPENDENCIES,
                        TaskFailurePolicy.FAIL_FAST,
                    ):
                        blocked.append(task)
                    else:
                        runnable.append(task)  # partial-results policies may proceed
                else:
                    runnable.append(task)

            if blocked and not runnable:
                # No task can proceed → mark blocked tasks failed and abort.
                for task in blocked:
                    rec = records[task.task_id]
                    rec.status = AgentExecutionStatus.FAILED
                    rec.errors = [
                        "Dependency failed and task failure policy forbids partial execution"
                    ]
                    rec.completed_at = time.monotonic()
                for task in pending:
                    if not _truly_terminal(task.task_id):
                        records[task.task_id].status = AgentExecutionStatus.FAILED
                        records[task.task_id].errors = [
                            "Run aborted because required dependencies failed"
                        ]
                errors.append(
                    f"Workflow blocked: {len(blocked)} task(s) cannot run because "
                    "required dependencies failed"
                )
                self._save_checkpoint(plan, records, errors)
                break

            # Approval gating: tasks that may run now without human approval
            # are split from approval-gated tasks.  Gated tasks are never
            # executed in this pass; they pause the workflow instead.  The
            # effective risk considers *tool* risk metadata from the registry
            # (server-controlled), so a planner cannot downgrade a task's risk
            # below the tools it requests.  Tasks already granted approval
            # (resumed run) are never re-gated.
            approved = approved_task_ids or set()
            gated: list[ExecutionPlanTask] = []
            executable: list[ExecutionPlanTask] = []
            for t in runnable:
                needs_approval = (
                    self._approval_service is not None
                    and self._effective_risk(t) in self._config.approval_required_risk_levels
                    and t.task_id not in approved
                )
                (gated if needs_approval else executable).append(t)

            # Execute all currently eligible non-gated work with bounded
            # concurrency, then pause at the approval-gated work.
            if executable:
                # Cancellation boundary 2: immediately before dispatching a wave.
                if self._cancelled():
                    return self._cancelled_outcome(plan, records, errors, wave_count, max_in_flight, start)
                wave_count += 1
                in_flight = self._execute_wave(
                    plan, executable, records,
                    request_id=request_id, workflow_id=workflow_id,
                    organization_id=organization_id, user_id=user_id, intent=intent,
                    errors=errors,
                )
                max_in_flight = max(max_in_flight, in_flight)

                # FAIL_FAST propagation: a FAIL_FAST task that exhausted retries
                # aborts the whole run — remaining (incl. gated) tasks never run,
                # and no task executes without approval.
                fail_fast_failure = any(
                    records[t.task_id].status
                    in (AgentExecutionStatus.FAILED, AgentExecutionStatus.TIMEOUT, AgentExecutionStatus.DENIED)
                    and t.failure_policy == TaskFailurePolicy.FAIL_FAST
                    for t in executable
                )
                if fail_fast_failure:
                    for task in pending:
                        rec = records[task.task_id]
                        if rec.status == AgentExecutionStatus.PENDING:
                            rec.status = AgentExecutionStatus.FAILED
                            rec.errors = ["Run aborted after a FAIL_FAST task failed"]
                    errors.append("Run aborted: a FAIL_FAST task failed")
                    self._save_checkpoint(plan, records, errors)
                    break

                self._save_checkpoint(plan, records, errors)

            # Pause at approval-gated work.  Only one approval is outstanding
            # at a time; gated tasks left behind stay PENDING and are
            # re-evaluated on resume, keeping decisions deterministic and
            # serialized.  A task that requires approval is never executed
            # before its approval is granted.
            if gated:
                gated_task = gated[0]
                approval = self._request_approval(
                    plan, gated_task, request_id, workflow_id,
                    organization_id, user_id, job_id,
                    risk_level=self._effective_risk(gated_task),
                )
                if approval:
                    rec = records[gated_task.task_id]
                    rec.approval_required = True
                    rec.approval_id = approval
                    self._save_checkpoint(plan, records, errors)
                    return RunOutcome(
                        records=records,
                        summary=self._summarize(plan, records, wave_count, max_in_flight, start),
                        status=RequestStatus.ACTION_REQUIRES_APPROVAL,
                        errors=errors,
                        approval_task_id=gated_task.task_id,
                        approval_id=approval,
                    )

        # ------------------------------------------------------------------
        summary = self._summarize(plan, records, wave_count, max_in_flight, start)
        summary.total_duration_ms = int((time.monotonic() - start) * 1000)
        summary.critical_path_ms = _critical_path_ms(plan.tasks, records)

        failed_ids = [
            tid for tid, rec in records.items()
            if rec.status in (AgentExecutionStatus.FAILED, AgentExecutionStatus.TIMEOUT, AgentExecutionStatus.DENIED)
        ]
        if failed_ids:
            status = RequestStatus.FAILED
            for tid in failed_ids:
                errors.append(
                    f"Task {tid} failed: {'; '.join(records[tid].errors or ['unknown error'])}"
                )
        else:
            status = RequestStatus.COMPLETED

        return RunOutcome(
            records=records,
            summary=summary,
            status=status,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    _RISK_RANK: ClassVar[dict[str, int]] = {
        "low": 0, "medium": 1, "high": 2, "critical": 3
    }

    def _effective_risk(self, task: ExecutionPlanTask) -> str:
        """Highest of the task's declared risk and its tools' server risk."""
        best = task.risk_level.lower()
        if self._agent_factory is not None:
            tool_name = str((task.input_data or {}).get("tool_name", ""))
            tool = self._agent_factory.registry.get(tool_name)
            if tool is not None:
                tool_risk = tool.definition.risk_level.lower()
                if self._RISK_RANK.get(tool_risk, 0) > self._RISK_RANK.get(best, 0):
                    best = tool_risk
        return best

    def _request_approval(
        self,
        plan: ExecutionPlan,
        task: ExecutionPlanTask,
        request_id: str,
        workflow_id: str,
        organization_id: str,
        user_id: str,
        job_id: str,
        risk_level: str = "high",
    ) -> str:
        """Create a persisted approval request; returns its ID or ''."""
        if self._approval_service is None:
            return ""
        try:
            from aegisforge.domain.models import RiskLevel

            approval = self._approval_service.create_approval_request(
                job_id=job_id or plan.plan_id,
                request_id=request_id,
                workflow_id=workflow_id,
                action_description=task.description,
                requested_by=user_id or "system",
                organization_id=organization_id,
                risk_level=RiskLevel(risk_level),
                reason=task.expected_output_description or task.description,
            )
            if self._audit_callback:
                self._audit_callback(
                    "workflow.paused_for_approval",
                    "task",
                    {"task_id": task.task_id, "approval_id": approval.approval_id},
                )
            return approval.approval_id
        except Exception as exc:  # approval failure must not silently proceed
            logger.exception("Failed to create approval request for task %s", task.task_id)
            raise RuntimeError(f"Approval required for task {task.task_id} but could not be created: {exc}") from exc

    def _execute_wave(
        self,
        plan: ExecutionPlan,
        tasks: list[ExecutionPlanTask],
        records: dict[str, TaskExecutionRecord],
        *,
        request_id: str,
        workflow_id: str,
        organization_id: str,
        user_id: str,
        intent: str,
        errors: list[str] | None = None,
    ) -> int:
        """Run a set of ready tasks with bounded concurrency."""
        if not tasks:
            return 0
        if errors is None:
            errors = []
        concurrency = max(1, min(self._config.max_concurrency, len(tasks)))
        if self._agent_factory is None:
            self._agent_factory = AgentFactory()
        try:
            record_task_concurrency(concurrency)
        except Exception:  # noqa: S110 - observability must never break execution
            pass

        futures: dict[Any, ExecutionPlanTask] = {}
        pool = ThreadPoolExecutor(max_workers=concurrency)

        # Phase 6E: task-level durable checkpointing.  A wave-boundary-only
        # checkpoint loses intra-wave completions when the worker crashes (or
        # when one long-running task holds the wave open).  Each task's done
        # callback emits a checkpoint the moment that task reaches a terminal
        # state, so recovered workflows resume from the last completed TASK,
        # not the last completed WAVE.
        done_tasks: set[str] = set()
        done_lock = threading.Lock()

        def _on_task_terminal(future: Any) -> None:
            try:
                task = futures.get(future)
                with done_lock:
                    if task is not None:
                        done_tasks.add(task.task_id)
                self._save_task_checkpoint(
                    plan, records, errors, done_tasks, done_lock, futures,
                    completed_task_id=task.task_id if task is not None else None,
                )
            except Exception:  # noqa: S110 — checkpointing must never break the run
                pass

        try:
            for task in tasks:
                if records[task.task_id].status != AgentExecutionStatus.PENDING:
                    continue
                future = pool.submit(
                    bind_context(self._run_task_with_retries),  # keep the trace across the wave pool
                    task,
                    records,
                    plan,
                    request_id=request_id,
                    workflow_id=workflow_id,
                    organization_id=organization_id,
                    user_id=user_id,
                    intent=intent,
                )
                # Register the mapping BEFORE attaching the callback so the
                # callback can always resolve which task completed.
                futures[future] = task
                future.add_done_callback(_on_task_terminal)

            for future, task in futures.items():
                total_budget = task.timeout_seconds * (task.max_retries + 1)
                try:
                    future.result(timeout=total_budget)
                except _FutureTimeout:
                    rec = records[task.task_id]
                    if rec.status == AgentExecutionStatus.PENDING:
                        rec.status = AgentExecutionStatus.TIMEOUT
                        rec.errors = [f"Task exceeded total budget of {total_budget}s"]
                        rec.completed_at = time.monotonic()
                except Exception as exc:  # pragma: no cover - defensive
                    rec = records[task.task_id]
                    if rec.status == AgentExecutionStatus.PENDING:
                        rec.status = AgentExecutionStatus.FAILED
                        rec.errors = [f"Unhandled scheduler error: {exc}"]
                        rec.completed_at = time.monotonic()
        finally:
            # A running Python thread cannot be force-cancelled.  Do not wait
            # for timed-out agent work here; its result is never authoritative
            # after the record has been marked terminal.
            pool.shutdown(wait=False, cancel_futures=True)
        return concurrency

    def _classify_failure(self, errors: list[str], status: Any) -> str:
        """Classify a failure type for recovery decisions (Phase 5.3E, extended 6G).

        Bounded taxonomy — returns exactly one of:

        - ``timeout``        — the task/tool exceeded its time budget.
        - ``transient``      — connection/transport/temporary downstream
          failures; safe to retry (retry with backoff is meaningful).
        - ``unavailable``    — tool/service explicitly unavailable, including
          circuit-open fast-fails (CIRCUIT_OPEN) and "tool not connected".
        - ``model``          — LLM provider failures (rate limit, bad output,
          provider outage).
        - ``permission``     — DENIED by policy. NEVER retried automatically;
          requires human/policy action.
        - ``configuration``  — missing configuration/registration. Deterministic
          failure; retrying without configuration change cannot succeed.
        - ``dependency``     — a required upstream dependency failed.
        - ``unknown``        — unclassified. Retried cautiously within bounds.

        "CIRCUIT_OPEN" (from the tool circuit breaker) is classified as
        ``unavailable`` — a recovery decision may retry or pick an alternate
        tool, but the circuit itself enforces bounded probing.
        """
        error_text = ";".join(errors).lower() if errors else ""
        status_val = status.value if hasattr(status, "value") else str(status)

        if status_val == "timeout":
            return "timeout"
        if status_val == "denied":
            return "permission"
        if "circuit_open" in error_text:
            return "unavailable"
        if any(
            kw in error_text
            for kw in ["rate limit", "quota", "model", "llm", "completion"]
        ):
            return "model"
        if any(
            kw in error_text
            for kw in ["not connected", "refused", "connection", "transport"]
        ):
            return "transient"
        if any(kw in error_text for kw in ["unavailable", "temporarily", "circuit"]):
            return "unavailable"
        if any(
            kw in error_text
            for kw in ["not configured", "not available", "not registered", "not found"]
        ):
            return "configuration"
        if any(kw in error_text for kw in ["dependency", "required dependency", "blocked"]):
            return "dependency"
        return "unknown"

    def _suggest_recovery(self, failure_type: str, retry_count: int, max_retries: int) -> dict[str, Any]:
        """Suggest a recovery strategy based on failure classification.

        Phase 6G contract (stricter than Phase 5.3E):

        - Permission/policy failures are NEVER retried or auto-recovered;
          they escalate to humans.  Retrying a deterministic policy denial
          cannot succeed and may constitute a policy violation.
        - Timeout, transient, and unavailable failures retry within the
          bounded per-task retry budget.
        - Model failures retry within bounds (provider issues are often
          transient but can be deterministic — the bounded budget caps both).
        - Configuration and dependency failures never retry (deterministic;
          bounded skips avoid burning budget on impossible work).
        - Unknown failures retry cautiously within the bounded budget only —
          never outside it, and never for tasks whose policy forbids retry.
        """
        remaining = max_retries - retry_count

        if failure_type == "permission":
            return {
                "action": "escalate",
                "reason": "Permission denied — requires policy review; automatic retry is forbidden",
                "recoverable": False,
            }
        if failure_type == "configuration":
            return {
                "action": "skip",
                "reason": "Configuration error — tool/agent not available; retrying cannot succeed without configuration change",
                "recoverable": False,
            }
        if failure_type == "dependency":
            return {
                "action": "skip",
                "reason": "Required dependency failed",
                "recoverable": False,
            }
        if failure_type == "timeout" and remaining > 0:
            return {
                "action": "retry_with_extended_timeout",
                "reason": f"Timeout with {remaining} retries remaining",
                "recoverable": True,
            }
        if failure_type == "transient" and remaining > 0:
            return {
                "action": "retry",
                "reason": f"Transient failure with {remaining} retries remaining",
                "recoverable": True,
            }
        if failure_type == "unavailable" and remaining > 0:
            return {
                "action": "retry",
                "reason": f"Tool/service unavailable (possibly circuit-open) with {remaining} retries remaining",
                "recoverable": True,
            }
        if failure_type == "model" and remaining > 0:
            return {
                "action": "retry",
                "reason": f"Model failure with {remaining} retries remaining",
                "recoverable": True,
            }
        # Unknown or exhausted retries
        if remaining > 0:
            return {
                "action": "retry",
                "reason": f"Unknown failure with {remaining} retries remaining",
                "recoverable": True,
            }
        return {
            "action": "abort",
            "reason": "All retries exhausted",
            "recoverable": False,
        }

    def _run_task_with_retries(
        self,
        task: ExecutionPlanTask,
        records: dict[str, TaskExecutionRecord],
        plan: ExecutionPlan,
        *,
        request_id: str,
        workflow_id: str,
        organization_id: str,
        user_id: str,
        intent: str,
    ) -> None:
        """Run one task with its own retry/timeout handling (worker thread).

        Phase 5.3E: Adds structured failure classification and recovery
        decision logging for observability.
        """
        record = records[task.task_id]
        started = time.monotonic()
        record.started_at = started
        record.worker_id = f"worker-{uuid.uuid4().hex[:8]}"
        attempts = task.max_retries + 1
        recovery_log: list[dict[str, Any]] = []

        for attempt in range(attempts):
            # Cancellation boundary 3: before every attempt (including retries).
            # The task is left PENDING (not failed) so it is never retried or
            # reported as a failure; the scheduler loop then returns CANCELLED.
            # An attempt already inside an agent/tool call is not preempted.
            if self._cancelled():
                record.status = AgentExecutionStatus.PENDING
                record.errors = ["Cancelled before execution"]
                return
            if attempt > 0:
                if record.status == AgentExecutionStatus.TIMEOUT:
                    return
                if task.retry_delay_seconds > 0:
                    time.sleep(task.retry_delay_seconds)
                record.retry_count = attempt
                try:
                    record_agent_execution(task.assigned_agent_type.value, "retry", 0)
                    record_task_retry(task.assigned_agent_type.value)
                except Exception:  # noqa: S110 - observability must never break execution
                    pass
            try:
                result = self._execute_task_agent(
                    task, records, plan, request_id=request_id,
                    workflow_id=workflow_id, organization_id=organization_id,
                    user_id=user_id, intent=intent,
                )
            except TaskRunError as exc:
                if record.status == AgentExecutionStatus.TIMEOUT:
                    return
                record.status = AgentExecutionStatus.FAILED
                record.errors = [str(exc)]
                record.completed_at = time.monotonic()
                record.duration_ms = int((time.monotonic() - started) * 1000)
                return
            except Exception as exc:  # agent-level safety net
                if record.status == AgentExecutionStatus.TIMEOUT:
                    return
                record.status = AgentExecutionStatus.FAILED
                record.errors = [f"Agent execution failed: {exc}"]
                record.completed_at = time.monotonic()
                record.duration_ms = int((time.monotonic() - started) * 1000)
                return

            if record.status == AgentExecutionStatus.TIMEOUT:
                return
            if result.status == AgentExecutionStatus.COMPLETED:
                record.status = AgentExecutionStatus.COMPLETED
                record.output = dict(result.result)
                record.summary = result.summary
                record.evidence = result.evidence
                record.tool_calls = result.tool_calls
                record.errors = list(result.errors)
                record.completed_at = time.monotonic()
                record.duration_ms = int((time.monotonic() - started) * 1000)
                self._record_metrics(task, record)
                return

            # Failed / denied / timeout → record and retry if attempts remain.
            record.status = result.status
            record.errors = list(result.errors or [f"Agent finished with status {result.status.value}"])

            # Phase 5.3E/6G: Classify failure and log recovery decision
            failure_type = self._classify_failure(record.errors, result.status)
            recovery = self._suggest_recovery(failure_type, attempt, task.max_retries)
            recovery_log.append({
                "attempt": attempt + 1,
                "failure_type": failure_type,
                "recovery_action": recovery["action"],
                "recoverable": recovery["recoverable"],
                "reason": recovery["reason"],
            })
            try:
                from aegisforge.observability.metrics import record_failure_classification

                record_failure_classification(failure_type, recovery["action"])
            except Exception:  # noqa: S110 - observability must never break execution
                pass
            logger.info(
                "Task %s attempt %d/%d: failure_type=%s, recovery=%s",
                task.task_id, attempt + 1, attempts,
                failure_type, recovery["action"],
            )

            if attempt < attempts - 1:
                record.status = AgentExecutionStatus.PENDING  # allow retry loop
                continue
        record.completed_at = time.monotonic()
        record.duration_ms = int((time.monotonic() - started) * 1000)
        # Attach recovery log to record metadata for observability
        if recovery_log:
            record.output["_recovery_log"] = recovery_log
        self._record_metrics(task, record)

    @staticmethod
    def _record_metrics(task: ExecutionPlanTask, record: TaskExecutionRecord) -> None:
        """Record per-task Prometheus metrics (never allowed to break the run)."""
        try:
            record_task_execution(
                task.assigned_agent_type.value,
                record.status.value,
                record.duration_ms,
            )
        except Exception:  # noqa: S110 - observability must never break execution
            pass

    def _execute_task_agent(
        self,
        task: ExecutionPlanTask,
        records: dict[str, TaskExecutionRecord],
        plan: ExecutionPlan,
        *,
        request_id: str,
        workflow_id: str,
        organization_id: str,
        user_id: str,
        intent: str,
    ) -> AgentResult:
        assert self._agent_factory is not None
        agent = self._agent_factory.build(task, workflow_id)
        input_data, warnings = TaskInputResolver.resolve(task, records)

        permissions = [
            PermissionSpec(name=perm, allow=True)
            for perm in task.tool_permissions_required
        ]
        context = AgentExecutionContext(
            request_id=request_id,
            workflow_id=workflow_id,
            task_id=task.task_id,
            user_id=user_id,
            organization_id=organization_id,
            permissions=permissions,
            metadata={"run_phase": "multi_agent", "intent": intent[:500]},
        )
        single = ThreadPoolExecutor(max_workers=1)
        future = single.submit(bind_context(agent.execute), input_data, context)
        try:
            result = future.result(timeout=task.timeout_seconds)
        except _FutureTimeout:
            future.cancel()
            result = AgentResult(
                agent_name=agent.name,
                agent_type=task.assigned_agent_type,
                status=AgentExecutionStatus.TIMEOUT,
                summary=f"Task {task.task_id} timed out after {task.timeout_seconds}s",
                errors=[f"Timeout after {task.timeout_seconds}s"],
            )
        finally:
            # Python cannot stop a running thread, but the caller must not
            # block and the late result is discarded by this invocation.
            single.shutdown(wait=False, cancel_futures=True)
        if warnings and not result.errors:
            # Missing referenced inputs are surfaced as warnings on the record.
            result = AgentResult(
                    agent_name=result.agent_name,
                    agent_type=result.agent_type,
                    status=result.status,
                    summary=result.summary,
                    result=result.result,
                    evidence=result.evidence,
                    tool_calls=result.tool_calls,
                    confidence=result.confidence,
                    errors=list(result.errors) + [f"Input warnings: {'; '.join(warnings)}"],
                )
        return result

    def _save_checkpoint(
        self,
        plan: ExecutionPlan,
        records: dict[str, TaskExecutionRecord],
        errors: list[str],
    ) -> None:
        if self._checkpoint_callback is None:
            return
        try:
            self._checkpoint_callback(
                {
                    "task_records": {
                        tid: rec.model_dump(mode="json") for tid, rec in records.items()
                    },
                    "errors": errors,
                }
            )
        except Exception as exc:  # checkpointing must never break the run
            logger.warning("Checkpoint callback failed: %s", exc)

    def _save_task_checkpoint(
        self,
        plan: ExecutionPlan,
        records: dict[str, TaskExecutionRecord],
        errors: list[str],
        done_tasks: set[str],
        done_lock: threading.Lock,
        futures: dict[Any, ExecutionPlanTask],
        completed_task_id: str | None = None,
    ) -> None:
        """Phase 6E: task-level durable checkpoint (per-task granularity).

        Emitted from a worker thread the moment a task reaches a terminal
        state, so a mid-wave crash never loses already-completed task work.

        Snapshot safety: records of tasks whose futures have NOT completed
        are captured as fresh PENDING stubs instead of live records.  A
        mid-finalization record could otherwise be observed as COMPLETED
        before its output fields are set, which would make a resumed run
        skip a task whose output was never checkpointed.  Stubbing a
        possibly-finished task as PENDING is always safe: the task is
        re-executed (at-least-once semantics) instead of skipped.

        Tasks outside the current wave (terminal records restored from a
        previous checkpoint, gated tasks) are dumped live: only the main
        thread ever mutates them, and it does not mutate them during a wave.
        """
        if self._checkpoint_callback is None:
            return
        from aegisforge.observability.metrics import observe_checkpoint_save

        wave_task_ids = {t.task_id for t in futures.values()}
        with done_lock:
            done = set(done_tasks)

        snapshot: dict[str, dict[str, Any]] = {}
        for task in plan.tasks:
            rec = records.get(task.task_id)
            if rec is None:
                continue
            if task.task_id in wave_task_ids and task.task_id not in done:
                snapshot[task.task_id] = TaskExecutionRecord(
                    task_id=task.task_id,
                    description=task.description,
                    agent_type=task.assigned_agent_type.value,
                    status=AgentExecutionStatus.PENDING,
                    dependencies=list(task.dependencies),
                    max_retries=task.max_retries,
                    timeout_seconds=task.timeout_seconds,
                    failure_policy=task.failure_policy,
                ).model_dump(mode="json")
            else:
                snapshot[task.task_id] = rec.model_dump(mode="json")

        save_started = time.perf_counter()
        self._checkpoint_callback(
            {
                "task_records": snapshot,
                "errors": errors,
            }
        )
        try:
            observe_checkpoint_save("task", time.perf_counter() - save_started)
        except Exception:  # noqa: S110 — observability must never break execution
            pass

        # Bounded observability: count the terminal-state checkpoint by the
        # status of the task that just completed (its record is guaranteed
        # fully written — its own future resolved).
        if completed_task_id is not None:
            rec = records.get(completed_task_id)
            if rec is not None and rec.status != AgentExecutionStatus.PENDING:
                try:
                    record_workflow_task_checkpoint(rec.status.value)
                except Exception:  # noqa: S110 - observability must never break execution
                    pass

    def _summarize(
        self,
        plan: ExecutionPlan,
        records: dict[str, TaskExecutionRecord],
        wave_count: int,
        max_in_flight: int,
        start: float,
    ) -> ExecutionRunSummary:
        summary = ExecutionRunSummary(total_tasks=len(plan.tasks))
        for rec in records.values():
            if rec.status == AgentExecutionStatus.COMPLETED:
                summary.completed_tasks += 1
            elif rec.status in (AgentExecutionStatus.FAILED, AgentExecutionStatus.DENIED):
                summary.failed_tasks += 1
            elif rec.status == AgentExecutionStatus.TIMEOUT:
                summary.timed_out_tasks += 1
            elif rec.status == AgentExecutionStatus.PENDING:
                summary.skipped_tasks += 1
            if rec.retry_count:
                summary.retried_tasks += 1
        summary.wave_count = wave_count
        summary.max_concurrency_reached = max_in_flight
        elapsed = max(time.monotonic() - start, 0.0)
        if elapsed > 0 and wave_count > 0:
            summary.average_concurrency = round(
                summary.total_tasks / (elapsed / max(1, wave_count)), 3
            )
        return summary
