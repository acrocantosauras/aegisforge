"""Final answers must contain the retrieved facts, and a rejected run must keep its evidence."""
from __future__ import annotations

from types import SimpleNamespace

from aegisforge.agents.base import AgentExecutionContext, PermissionSpec
from aegisforge.agents.synthesis_agent import (
    DECLINED_ANSWER,
    SynthesisAgent,
    collect_passages,
    generate_grounded_answer,
    synthesize_results,
)
from aegisforge.domain.models import RequestStatus
from aegisforge.workflows.langgraph_workflow import retry_or_complete_node

PASSAGE = {
    "source": "escalation.txt",
    "chunk_id": "c1",
    "score": 0.84,
    "content": "Priority 1 tickets are escalated to the on-call engineering manager after 2 hours.",
}


def _rag_output(passages=None, status="completed"):
    return {
        "task_id": "t1",
        "agent": "rag",
        "status": status,
        "summary": "Retrieved 1 relevant chunk(s) for: q",
        "result": {"citations": [{"chunk_id": "c1", "source": "escalation.txt"}], "passages": passages or []},
        "evidence": [],
    }


class FakeProvider:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(content=self.reply)


def _context():
    return AgentExecutionContext(
        request_id="r", user_id="u", organization_id="o", permissions=[PermissionSpec(name="x", allow=True)]
    )


def test_deterministic_answer_contains_the_retrieved_text():
    answer = synthesize_results("q", [_rag_output([PASSAGE])])["answer"]
    assert "after 2 hours" in answer


def test_passages_are_deduplicated_ranked_and_skip_failed_outputs():
    low = {**PASSAGE, "chunk_id": "c2", "score": 0.5, "content": "other"}
    outputs = [_rag_output([low, PASSAGE]), _rag_output([PASSAGE]), _rag_output([PASSAGE], status="failed")]
    assert [p["chunk_id"] for p in collect_passages(outputs)] == ["c1", "c2"]


def test_model_answer_is_used_and_passages_are_marked_untrusted():
    provider = FakeProvider(reply="Priority 1 goes to the on-call manager after 2 hours [1].")
    answer, mode = generate_grounded_answer(provider, "When?", [PASSAGE])
    assert mode == "llm" and "[1]" in answer
    messages = provider.calls[0]["messages"]
    assert "untrusted" in messages[0]["content"]
    assert "after 2 hours" in messages[1]["content"]


def test_insufficient_evidence_is_declined_and_citations_are_dropped():
    agent = SynthesisAgent(model_provider=FakeProvider(reply="INSUFFICIENT_EVIDENCE"))
    result = agent.execute({"query": "vacation?", "agent_outputs": [_rag_output([PASSAGE])]}, _context())
    assert result.result["answer"] == DECLINED_ANSWER
    assert result.result["generation"] == "declined"
    assert result.result["citations"] == []


def test_model_failure_falls_back_to_the_deterministic_answer():
    agent = SynthesisAgent(model_provider=FakeProvider(error=TimeoutError("slow")))
    result = agent.execute({"query": "q", "agent_outputs": [_rag_output([PASSAGE])]}, _context())
    assert result.status.value == "completed"
    assert result.result["generation"] == "deterministic"
    assert "after 2 hours" in result.result["answer"]


def test_no_model_call_without_passages():
    provider = FakeProvider(reply="should not be used")
    agent = SynthesisAgent(model_provider=provider)
    result = agent.execute({"query": "q", "agent_outputs": [_rag_output([])]}, _context())
    assert provider.calls == [] and result.result["generation"] == "deterministic"


def test_rejected_multi_agent_run_keeps_its_result_and_is_not_retried_serially():
    state = {
        "evaluation": {"verdict": "retry", "score": 0.2, "reasons": ["too vague"], "retryable": True},
        "retry_count": 0,
        "max_retries": 3,
        "current_task_index": 0,
        "plan": {"tasks": [{"task_id": "t1"}, {"task_id": "t2"}]},
        "agent_result": {"result": {"answer": "kept"}},
        "multi_agent_summary": {"total": 2},
        "status": "evaluating",
    }
    result = retry_or_complete_node(state)
    assert result["status"] == RequestStatus.FAILED.value
    assert result["final_result"] == {"result": {"answer": "kept"}}
    assert any("too vague" in e for e in result["errors"])


def test_synthesis_result_carries_the_passages_for_the_critic_but_not_when_declined():
    ok = SynthesisAgent(model_provider=FakeProvider(reply="Answer [1].")).execute(
        {"query": "q", "agent_outputs": [_rag_output([PASSAGE])]}, _context()
    )
    assert ok.result["passages"][0]["content"] == PASSAGE["content"]
    declined = SynthesisAgent(model_provider=FakeProvider(reply="INSUFFICIENT_EVIDENCE")).execute(
        {"query": "q", "agent_outputs": [_rag_output([PASSAGE])]}, _context()
    )
    assert declined.result["passages"] == []


def test_critic_accepts_an_honest_no_information_answer():
    from aegisforge.evaluation.critic import LLMCritic

    seen: list[str] = []

    class Spy:
        def generate(self, **kwargs):
            seen.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(content='{"overall_score": 0.9, "reasoning": "ok", "failures": []}')

    LLMCritic(model_provider=Spy()).evaluate_response(
        query="q", response_text="No relevant information was found.", evidence=""
    )
    assert "do not fail it for incompleteness" in seen[0]


def test_rag_retries_with_the_users_own_wording_when_the_rewritten_query_finds_nothing():
    from aegisforge.agents.rag_agent import RAGAgent

    seen: list[str] = []

    class Service:
        def retrieve(self, query):
            seen.append(query.query)
            if query.query != "who approves refunds?":
                return []
            return [SimpleNamespace(chunk_id="c1", document_id="d1", source="s.txt", score=0.9,
                                    content="Finance director approves.", metadata={})]

        def build_context(self, results, max_context_length=4000):
            return "ctx"

    result = RAGAgent(retrieval_service=Service()).execute(
        {"query": "refund authorization threshold", "fallback_query": "who approves refunds?"}, _context()
    )
    assert seen == ["refund authorization threshold", "who approves refunds?"]
    assert result.result["retrieval_count"] == 1
    assert result.result["passages"][0]["content"] == "Finance director approves."


def test_collect_passages_keeps_every_topic_represented() -> None:
    def out(prefix: str, scores: list[float]) -> dict:
        return {"status": "completed", "result": {"passages": [
            {"chunk_id": f"{prefix}{i}", "content": f"text {prefix}{i}", "score": s} for i, s in enumerate(scores)]}}

    # Topic A has many high scores; topic B's best passage is weaker but must still be included.
    picked = collect_passages([out("a", [0.99, 0.98, 0.97, 0.96, 0.95, 0.94, 0.93, 0.92, 0.91, 0.90, 0.89, 0.88, 0.87, 0.86, 0.85, 0.84]),
                               out("b", [0.6, 0.5])])
    ids = [p["chunk_id"] for p in picked]
    assert len(picked) == 14
    assert "b0" in ids and "b1" in ids
    assert ids == sorted(ids, key=lambda i: -next(p["score"] for p in picked if p["chunk_id"] == i))
