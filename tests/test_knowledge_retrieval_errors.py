"""Retrieval failures must never look like 'no results'."""
from __future__ import annotations

import pytest

from aegisforge.agents.base import AgentExecutionContext
from aegisforge.agents.rag_agent import RAGAgent
from aegisforge.domain.models import AgentExecutionStatus, RetrievalQuery, RetrievalResult
from aegisforge.rag.errors import (
    KnowledgeQueryError,
    KnowledgeRetrievalError,
    KnowledgeTimeoutError,
    KnowledgeUnavailableError,
    classify_db_error,
)
from aegisforge.rag.hybrid import HybridRetrievalService
from aegisforge.rag.retrieval import RetrievalService


class _DbErr(Exception):
    def __init__(self, msg: str, sqlstate: str = "") -> None:
        super().__init__(msg)
        self.sqlstate = sqlstate


class _Wrapped(Exception):
    def __init__(self, orig: Exception) -> None:
        super().__init__(str(orig))
        self.orig = orig


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_Wrapped(_DbErr("canceling statement due to statement timeout", "57014")), KnowledgeTimeoutError),
        (_Wrapped(_DbErr("connection refused", "")), KnowledgeUnavailableError),
        (_Wrapped(_DbErr("server closed the connection unexpectedly", "57P01")), KnowledgeUnavailableError),
        (_Wrapped(_DbErr("too many connections", "53300")), KnowledgeUnavailableError),
        (_Wrapped(_DbErr('type "vector" does not exist', "42704")), KnowledgeQueryError),
        (_Wrapped(_DbErr("different vector dimensions 3 and 384", "22000")), KnowledgeQueryError),
        (TimeoutError("client side"), KnowledgeTimeoutError),
        (ValueError("something else"), KnowledgeRetrievalError),
    ],
)
def test_classification(exc, expected):
    err = classify_db_error(exc)
    assert type(err) is expected
    assert err.__cause__ is exc


def test_classification_looks_through_runtime_error_wrapper():
    inner = _Wrapped(_DbErr("connection refused"))
    wrapper = RuntimeError("pgvector initialization failed")
    wrapper.__cause__ = inner
    assert isinstance(classify_db_error(wrapper), KnowledgeUnavailableError)


def test_error_messages_do_not_leak_sql_or_parameters():
    err = classify_db_error(_Wrapped(_DbErr("syntax error at SELECT secret FROM t WHERE token='abc'", "42601")))
    assert "secret" not in str(err) and "abc" not in str(err)


class _FailingRetrieval(RetrievalService):
    def __init__(self, error: Exception | None = None, results=None) -> None:  # type: ignore[no-untyped-def]
        self._error, self._results = error, results or []

    def retrieve(self, query):  # type: ignore[no-untyped-def]
        if self._error:
            raise self._error
        return self._results

    def build_context(self, results, max_context_length=4000):  # type: ignore[no-untyped-def]
        return "ctx" if results else ""


def _ctx() -> AgentExecutionContext:
    return AgentExecutionContext(request_id="r", user_id="u", organization_id="org-1", task_id="t")


def _run(service):  # type: ignore[no-untyped-def]
    return RAGAgent(retrieval_service=service).execute({"query": "data access policy"}, _ctx())


class TestRagAgentOutcomes:
    def test_results_found(self):
        hit = RetrievalResult(chunk_id="c1", document_id="d1", content="policy text", score=0.9, source="doc.pdf")
        r = _run(_FailingRetrieval(results=[hit]))
        assert r.status == AgentExecutionStatus.COMPLETED
        assert r.result["retrieval_status"] == "ok" and r.result["citations"]

    def test_no_relevant_information_is_a_successful_empty_search(self):
        r = _run(_FailingRetrieval(results=[]))
        assert r.status == AgentExecutionStatus.COMPLETED
        assert r.result["retrieval_status"] == "no_results"
        assert "No relevant knowledge found" in r.summary

    @pytest.mark.parametrize(
        ("error", "status", "kind"),
        [
            (KnowledgeUnavailableError("db down"), "unavailable", "unavailable"),
            (KnowledgeTimeoutError("slow"), "unavailable", "timeout"),
            (KnowledgeQueryError("bad vector"), "failed", "invalid_query"),
            (KnowledgeRetrievalError("boom"), "failed", "failed"),
        ],
    )
    def test_failed_retrieval_is_a_failed_task_never_no_results(self, error, status, kind):
        r = _run(_FailingRetrieval(error=error))
        assert r.status == AgentExecutionStatus.FAILED
        assert r.result["retrieval_status"] == status
        assert r.result["retrieval_error_kind"] == kind
        assert r.result["context_available"] is False
        assert r.errors and r.errors[0].startswith(f"knowledge_retrieval_{kind}")
        assert "No relevant knowledge found" not in r.summary
        assert "could not be searched" in r.summary


class _Store:
    """Minimal store double for the hybrid service."""

    def __init__(self, lexical_error=None, lexical_hits=None):  # type: ignore[no-untyped-def]
        self._lexical_error, self._lexical_hits = lexical_error, lexical_hits or []

    def lexical_search(self, **kwargs):  # type: ignore[no-untyped-def]
        if self._lexical_error:
            raise self._lexical_error
        return self._lexical_hits


def _hybrid(semantic_results, store):  # type: ignore[no-untyped-def]
    return HybridRetrievalService(semantic=_FailingRetrieval(results=semantic_results), vector_store=store)  # type: ignore[arg-type]


_Q = RetrievalQuery(query="policy", organization_id="org-1", user_id="u", top_k=3)


class TestHybridPropagation:
    def test_semantic_failure_propagates(self):
        h = HybridRetrievalService(
            semantic=_FailingRetrieval(error=KnowledgeUnavailableError("down")), vector_store=_Store()  # type: ignore[arg-type]
        )
        with pytest.raises(KnowledgeUnavailableError):
            h.retrieve(_Q)

    def test_lexical_failure_with_no_semantic_results_is_not_an_empty_result(self):
        with pytest.raises(KnowledgeRetrievalError):
            _hybrid([], _Store(lexical_error=KnowledgeUnavailableError("down"))).retrieve(_Q)

    def test_lexical_failure_degrades_only_when_semantic_found_evidence(self):
        hit = RetrievalResult(chunk_id="c1", document_id="d", content="x", score=0.8, source="s")
        resp = _hybrid([hit], _Store(lexical_error=KnowledgeTimeoutError("slow"))).retrieve(_Q)
        assert [r.chunk_id for r in resp.results] == ["c1"]

    def test_healthy_empty_search_is_still_empty(self):
        assert _hybrid([], _Store()).retrieve(_Q).results == []


class TestWorkflowLevel:
    _INTENT = "Conduct enterprise knowledge research on the data access policy and summarize it with citations"

    def test_failed_knowledge_retrieval_fails_the_run_and_is_not_a_grounded_answer(self):
        from aegisforge.workflows.langgraph_workflow import execute_workflow

        state = execute_workflow(
            request_id="req-rag-fail",
            intent=self._INTENT,
            user_id="u",
            organization_id="org-1",
            retrieval_service=_FailingRetrieval(error=KnowledgeUnavailableError("db down")),
        )
        assert state["status"] == "failed", "run must not be reported as completed"
        text = repr(state)
        assert "knowledge_retrieval_unavailable" in text
        assert "No relevant knowledge found" not in text, "failure must not read as an empty search"

    def test_healthy_empty_search_is_not_reported_as_a_failure(self):
        from aegisforge.workflows.langgraph_workflow import execute_workflow

        state = execute_workflow(
            request_id="req-rag-empty",
            intent=self._INTENT,
            user_id="u",
            organization_id="org-1",
            retrieval_service=_FailingRetrieval(results=[]),
        )
        assert "knowledge_retrieval_" not in repr(state)


def test_pgvector_count_failure_is_typed_not_zero():
    """G-25: a failed count must not look like an empty knowledge base."""
    from sqlalchemy.exc import OperationalError

    from aegisforge.rag.errors import KnowledgeRetrievalError
    from aegisforge.rag.vector_store import PgVectorStore

    def factory():  # type: ignore[no-untyped-def]
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    store = PgVectorStore(factory)
    store._initialized = True  # skip DDL; exercise only the count path
    with pytest.raises(KnowledgeRetrievalError):
        store.count(organization_id="org", owner_id="u")
