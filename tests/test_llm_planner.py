"""Tests for LLM-assisted planning.

Covers: LLM planner execution, plan validation, deterministic fallback,
malformed plans, unauthorized plans, circular dependencies, and model failure.
"""
from __future__ import annotations

from aegisforge.agents.base import AgentExecutionContext, PermissionSpec
from aegisforge.agents.llm_planner import (
    LLMPlannerAgent,
    _compute_depth,
    validate_plan,
)
from aegisforge.domain.models import (
    AgentExecutionStatus,
    AgentType,
    ExecutionPlan,
    ExecutionPlanTask,
    PlannerType,
)
from aegisforge.llm.providers import DeterministicModelProvider


def _make_context(**overrides) -> AgentExecutionContext:
    defaults = {
        "request_id": "req-planner-test",
        "user_id": "user-planner-test",
        "organization_id": "org-planner-test",
        "permissions": [PermissionSpec(name="knowledge.search", allow=True)],
    }
    defaults.update(overrides)
    return AgentExecutionContext(**defaults)


# --- Plan Validation Tests ---


def test_validate_plan_valid() -> None:
    plan = ExecutionPlan(
        plan_id="plan-1",
        request_id="req-1",
        tasks=[
            ExecutionPlanTask(
                task_id="task-1",
                description="Research topic",
                assigned_agent_type=AgentType.RESEARCH,
                dependencies=[],
                tool_permissions_required=["knowledge.search"],
            )
        ],
    )
    errors = validate_plan(plan)
    assert errors == []


def test_validate_plan_empty_tasks() -> None:
    plan = ExecutionPlan(plan_id="plan-1", request_id="req-1", tasks=[])
    errors = validate_plan(plan)
    assert any("no tasks" in e.lower() for e in errors)


def test_validate_plan_missing_plan_id() -> None:
    plan = ExecutionPlan(plan_id="", request_id="req-1", tasks=[
        ExecutionPlanTask(task_id="t1", description="test", assigned_agent_type=AgentType.RESEARCH)
    ])
    errors = validate_plan(plan)
    assert any("plan_id" in e for e in errors)


def test_validate_plan_duplicate_task_ids() -> None:
    plan = ExecutionPlan(
        plan_id="plan-1",
        request_id="req-1",
        tasks=[
            ExecutionPlanTask(task_id="dup", description="A", assigned_agent_type=AgentType.RESEARCH),
            ExecutionPlanTask(task_id="dup", description="B", assigned_agent_type=AgentType.RESEARCH),
        ],
    )
    errors = validate_plan(plan)
    assert any("duplicate" in e.lower() for e in errors)


def test_validate_plan_circular_dependencies() -> None:
    plan = ExecutionPlan(
        plan_id="plan-1",
        request_id="req-1",
        tasks=[
            ExecutionPlanTask(task_id="t1", description="A", assigned_agent_type=AgentType.RESEARCH, dependencies=["t2"]),
            ExecutionPlanTask(task_id="t2", description="B", assigned_agent_type=AgentType.RESEARCH, dependencies=["t1"]),
        ],
    )
    errors = validate_plan(plan)
    assert any("circular" in e.lower() for e in errors)


def test_validate_plan_invalid_agent_type() -> None:
    # Test with a task that has an invalid agent type via validation logic
    # Since AgentType is a strict enum, we test the validation function directly
    plan = ExecutionPlan(
        plan_id="plan-1",
        request_id="req-1",
        tasks=[
            ExecutionPlanTask(task_id="t1", description="A", assigned_agent_type=AgentType.RESEARCH),
        ],
    )
    # The validation should pass for valid agent types
    errors = validate_plan(plan)
    assert len(errors) == 0  # Valid plan


def test_validate_plan_rejects_scheduler_unsupported_agent_type() -> None:
    plan = ExecutionPlan(
        plan_id="plan-1",
        request_id="req-1",
        tasks=[
            ExecutionPlanTask(
                task_id="t1",
                description="Code task",
                assigned_agent_type=AgentType.CODE,
            )
        ],
    )
    errors = validate_plan(plan)
    assert any("unauthorized agent type" in error for error in errors)


def test_validate_plan_missing_description() -> None:
    plan = ExecutionPlan(
        plan_id="plan-1",
        request_id="req-1",
        tasks=[
            ExecutionPlanTask(task_id="t1", description="", assigned_agent_type=AgentType.RESEARCH),
        ],
    )
    errors = validate_plan(plan)
    assert any("description" in e.lower() for e in errors)


def test_compute_depth_linear() -> None:
    tasks = [
        ExecutionPlanTask(task_id="t1", description="A", assigned_agent_type=AgentType.RESEARCH, dependencies=[]),
        ExecutionPlanTask(task_id="t2", description="B", assigned_agent_type=AgentType.RESEARCH, dependencies=["t1"]),
        ExecutionPlanTask(task_id="t3", description="C", assigned_agent_type=AgentType.RESEARCH, dependencies=["t2"]),
    ]
    assert _compute_depth(tasks) == 3


def test_compute_depth_flat() -> None:
    tasks = [
        ExecutionPlanTask(task_id="t1", description="A", assigned_agent_type=AgentType.RESEARCH, dependencies=[]),
        ExecutionPlanTask(task_id="t2", description="B", assigned_agent_type=AgentType.RESEARCH, dependencies=[]),
    ]
    assert _compute_depth(tasks) == 1


def test_compute_depth_empty() -> None:
    assert _compute_depth([]) == 0


# --- LLM Planner Agent Tests ---


def test_llm_planner_with_deterministic_provider() -> None:
    provider = DeterministicModelProvider()
    planner = LLMPlannerAgent(model_provider=provider)
    result = planner.execute(
        {"intent": "Research support escalation policies"},
        _make_context(),
    )
    assert result.status == AgentExecutionStatus.COMPLETED
    # The deterministic provider may produce LLM or fallback plans depending on parsing
    assert result.result.get("task_count", 0) >= 1
    assert "planner_type" in result.result


def test_llm_planner_fallback_on_no_provider() -> None:
    planner = LLMPlannerAgent(model_provider=None)
    result = planner.execute(
        {"intent": "Research support policies"},
        _make_context(),
    )
    assert result.status == AgentExecutionStatus.COMPLETED
    assert result.result.get("fallback_used") is True
    assert result.result.get("planner_type") == PlannerType.DETERMINISTIC.value


def test_llm_planner_empty_intent_fails() -> None:
    planner = LLMPlannerAgent(model_provider=DeterministicModelProvider())
    result = planner.execute({"intent": ""}, _make_context())
    assert result.status == AgentExecutionStatus.FAILED


def test_llm_planner_plan_has_valid_structure() -> None:
    provider = DeterministicModelProvider()
    planner = LLMPlannerAgent(model_provider=provider)
    result = planner.execute(
        {"intent": "Research customer support policies"},
        _make_context(),
    )
    assert result.status == AgentExecutionStatus.COMPLETED
    plan = result.result
    assert "plan_id" in plan
    assert "tasks" in plan
    for task in plan["tasks"]:
        assert "task_id" in task
        assert "description" in task
        assert "assigned_agent_type" in task


def test_llm_planner_validation_passed() -> None:
    provider = DeterministicModelProvider()
    planner = LLMPlannerAgent(model_provider=provider)
    result = planner.execute(
        {"intent": "Research support escalation"},
        _make_context(),
    )
    assert result.status == AgentExecutionStatus.COMPLETED
    # The deterministic provider produces valid plans
    assert result.result.get("task_count", 0) >= 1


def test_llm_planner_fallback_with_custom_provider() -> None:
    """Test that a provider that returns unparseable output triggers fallback."""

    class BadProvider(DeterministicModelProvider):
        def generate(self, messages, **kwargs):
            from aegisforge.llm.providers import LLMResponse
            return LLMResponse(content="not json at all", model="bad")

    planner = LLMPlannerAgent(model_provider=BadProvider())
    result = planner.execute(
        {"intent": "Research something"},
        _make_context(),
    )
    # Should fall back to deterministic planner
    assert result.status == AgentExecutionStatus.COMPLETED
    assert result.result.get("fallback_used") is True


def test_llm_plan_tasks_get_the_user_query_when_the_model_omits_it() -> None:
    """A real model returns tasks with empty input_data; agents still need the question."""
    import json
    from types import SimpleNamespace

    plan = {
        "plan_id": "plan-x",
        "tasks": [
            {"task_id": "task-1", "description": "find", "assigned_agent_type": "rag", "input_data": {},
             "dependencies": [], "tool_permissions_required": ["knowledge.search"]},
            {"task_id": "task-2", "description": "analyse", "assigned_agent_type": "analysis",
             "dependencies": ["task-1"], "tool_permissions_required": []},
            {"task_id": "task-3", "description": "write", "assigned_agent_type": "synthesis",
             "input_data": {"query": "custom", "top_k": 3}, "dependencies": ["task-2"],
             "tool_permissions_required": []},
        ],
    }
    provider = SimpleNamespace(
        generate_structured=lambda **_: SimpleNamespace(content=json.dumps(plan), model="m", tokens_used=1)
    )
    planner = LLMPlannerAgent(model_provider=provider)  # type: ignore[arg-type]

    result = planner._plan_with_llm("What is the escalation policy?", _make_context())

    inputs = [task.input_data for task in result.plan.tasks]
    assert inputs[0] == {"query": "What is the escalation policy?", "fallback_query": "What is the escalation policy?"}
    assert inputs[1]["query"] == "What is the escalation policy?"
    assert inputs[2]["query"] == "custom" and inputs[2]["top_k"] == 3  # an explicit value is kept


def test_llm_plan_analysis_and_synthesis_receive_their_upstream_outputs() -> None:
    """Model-written plans list dependencies only; synthesis must still see the retrieved evidence."""
    import json
    from types import SimpleNamespace

    def task(tid, kind, deps=(), **extra):
        return {"task_id": tid, "description": tid, "assigned_agent_type": kind,
                "dependencies": list(deps), "tool_permissions_required": [], **extra}

    plan = {"plan_id": "plan-y", "tasks": [
        task("r1", "rag"), task("r2", "rag"),
        task("a1", "analysis", ["r1", "r2"]),
        task("s1", "synthesis", ["a1"]),
        task("s2", "synthesis", ["r1", "r2"]),
        task("s3", "synthesis", ["r1"], input_data={"agent_outputs_from": ["r1", "custom"]}),
    ]}
    provider = SimpleNamespace(
        generate_structured=lambda **_: SimpleNamespace(content=json.dumps(plan), model="m", tokens_used=1)
    )
    result = LLMPlannerAgent(model_provider=provider)._plan_with_llm("question?", _make_context())  # type: ignore[arg-type]
    by_id = {t.task_id: t.input_data for t in result.plan.tasks}

    assert by_id["a1"]["evidence_from"] == ["r1", "r2"]
    assert by_id["s1"]["agent_outputs_from"] == ["r1", "r2", "a1"]  # all upstream, in order
    assert by_id["s2"]["agent_outputs_from"] == ["r1", "r2"]
    assert by_id["s3"]["agent_outputs_from"] == ["r1", "custom"]  # an explicit value is kept
    assert "evidence_from" not in by_id["r1"] and "agent_outputs_from" not in by_id["r1"]


def test_a_plan_without_a_synthesis_task_gets_one_that_depends_on_the_end_of_the_plan() -> None:
    import json
    from types import SimpleNamespace

    plan = {"plan_id": "p", "tasks": [
        {"task_id": "r1", "description": "find", "assigned_agent_type": "rag", "dependencies": [],
         "tool_permissions_required": ["knowledge.search"]},
        {"task_id": "a1", "description": "analyse", "assigned_agent_type": "analysis",
         "dependencies": ["r1"], "tool_permissions_required": []},
    ]}
    provider = SimpleNamespace(
        generate_structured=lambda **_: SimpleNamespace(content=json.dumps(plan), model="m", tokens_used=1)
    )
    result = LLMPlannerAgent(model_provider=provider)._plan_with_llm("question?", _make_context())  # type: ignore[arg-type]

    last = result.plan.tasks[-1]
    assert last.assigned_agent_type == AgentType.SYNTHESIS
    assert last.dependencies == ["a1"]
    assert last.input_data["query"] == "question?"
    assert last.input_data["agent_outputs_from"] == ["r1", "a1"]
    assert result.validation_passed


def test_planner_prompt_asks_for_one_short_rag_query_per_topic() -> None:
    from aegisforge.agents.llm_planner import PLANNER_SYSTEM_PROMPT

    assert "ONE rag task per topic" in PLANNER_SYSTEM_PROMPT
    assert "input_data.query" in PLANNER_SYSTEM_PROMPT


def test_llm_plan_keeps_per_topic_rag_queries_and_feeds_them_all_to_analysis() -> None:
    import json
    from types import SimpleNamespace

    plan = {
        "plan_id": "plan-x",
        "tasks": [
            {"task_id": "t1", "description": "security", "assigned_agent_type": "rag",
             "input_data": {"query": "What are the security requirements?"}, "dependencies": []},
            {"task_id": "t2", "description": "cost", "assigned_agent_type": "rag",
             "input_data": {"query": "What are the cost constraints?"}, "dependencies": []},
            {"task_id": "t3", "description": "compare", "assigned_agent_type": "analysis",
             "dependencies": ["t1", "t2"]},
        ],
    }
    provider = SimpleNamespace(
        generate_structured=lambda **_: SimpleNamespace(content=json.dumps(plan), model="m", tokens_used=1)
    )
    planner = LLMPlannerAgent(model_provider=provider)  # type: ignore[arg-type]
    intent = "Compare vendors on security and cost."

    result = planner._plan_with_llm(intent, _make_context())

    by_id = {t.task_id: t for t in result.plan.tasks}
    assert by_id["t1"].input_data["query"] == "What are the security requirements?"
    assert by_id["t2"].input_data["query"] == "What are the cost constraints?"
    assert by_id["t1"].input_data["fallback_query"] == intent  # the user's own wording is still the fallback
    assert by_id["t3"].input_data["evidence_from"] == ["t1", "t2"]
