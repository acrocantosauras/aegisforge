"""Synthetic knowledge must be labelled, never cited as real, and never served in production."""
from __future__ import annotations

import pytest

from aegisforge.agents.base import AgentExecutionContext, PermissionSpec
from aegisforge.agents.research_agent import ResearchAgent
from aegisforge.config import Settings, sample_knowledge_allowed
from aegisforge.tools import knowledge_tool
from aegisforge.tools.knowledge_tool import KnowledgeSearchTool
from aegisforge.tools.registry import ToolRegistry


def _s(**kw):
    return Settings(_env_file=None, database_url="sqlite:///:memory:", secret_key="x" * 40, **kw)


def _prod(**kw):
    return _s(environment="production", debug=False, rate_limit_enabled=True, **kw)


@pytest.mark.parametrize("env", ["development", "test", "demo", "staging"])
def test_non_production_environments_serve_labelled_sample_by_default(env):
    assert sample_knowledge_allowed(_s(environment=env))


def test_explicit_disable_works_outside_production():
    assert not sample_knowledge_allowed(_s(environment="development", sample_knowledge_enabled=False))


@pytest.mark.parametrize("env", ["production", "prod", "PRODUCTION"])
def test_production_never_serves_sample_knowledge(env):
    assert not sample_knowledge_allowed(_s(environment=env, debug=False, rate_limit_enabled=True))


def test_production_refuses_to_start_with_sample_knowledge_enabled():
    with pytest.raises(ValueError, match="SAMPLE_KNOWLEDGE_ENABLED"):
        _prod(sample_knowledge_enabled=True)


def test_production_with_explicit_false_or_unset_starts():
    assert not sample_knowledge_allowed(_prod(sample_knowledge_enabled=False))
    assert not sample_knowledge_allowed(_prod())


def test_tool_in_production_returns_no_invented_policy(monkeypatch):
    prod = _prod()
    monkeypatch.setattr(knowledge_tool, "get_settings", lambda: prod)
    out = KnowledgeSearchTool()._execute({"query": "data access policy"})
    assert out["source"] == "knowledge.search/disabled" and out["provenance"] == "none"
    assert "customer data" not in out["summary"].lower()


def test_synthetic_entries_are_labelled_and_do_not_look_like_real_sources(monkeypatch):
    monkeypatch.setattr(knowledge_tool, "get_settings", lambda: _s(environment="development"))
    for query in ("support escalation", "incident response", "data access", "code review"):
        out = KnowledgeSearchTool()._execute({"query": query})
        assert out["provenance"] == "synthetic-sample"
        assert out["source"].startswith("synthetic-sample/")
        assert not out["source"].startswith(("internal-policy/", "engineering/"))
        assert out["topic"].startswith("[SYNTHETIC]")
        assert out["summary"].startswith("SYNTHETIC SAMPLE DATA")
        assert out["last_reviewed"] == "", "invented review dates must not be served"


def _research(monkeypatch, settings, query):
    monkeypatch.setattr(knowledge_tool, "get_settings", lambda: settings)
    registry = ToolRegistry()
    registry.register(KnowledgeSearchTool())
    agent = ResearchAgent(registry=registry, permissions=[PermissionSpec(name="knowledge.search", allow=True)])
    ctx = AgentExecutionContext(
        request_id="r", user_id="u", organization_id="org-new",
        permissions=[PermissionSpec(name="knowledge.search", allow=True)],
    )
    return agent.execute({"query": query, "tool_name": "knowledge.search"}, ctx)


def test_new_org_in_production_gets_no_fabricated_evidence(monkeypatch):
    result = _research(monkeypatch, _prod(), "data access policy")
    assert result.evidence == [], "no citation may be produced"
    assert result.result["evidence_found"] is False
    assert result.confidence == 0.0
    assert "internal-policy" not in repr(result)


def test_sample_evidence_in_development_is_marked_synthetic_with_low_confidence(monkeypatch):
    result = _research(monkeypatch, _s(environment="development"), "data access policy")
    assert result.evidence and result.evidence[0]["provenance"] == "synthetic-sample"
    assert result.evidence[0]["source"].startswith("synthetic-sample/")
    assert result.confidence <= 0.3


def test_no_match_is_not_evidence(monkeypatch):
    result = _research(monkeypatch, _s(environment="development"), "quantum entanglement budget")
    assert result.evidence == [] and result.confidence == 0.0


def test_demo_documents_and_real_documents_are_distinguishable_in_rag_citations():
    from aegisforge.agents.rag_agent import RAGAgent
    from aegisforge.domain.models import RetrievalResult
    from aegisforge.rag.retrieval import RetrievalService

    class Svc(RetrievalService):
        def __init__(self, results):  # type: ignore[no-untyped-def]
            self._r = results

        def retrieve(self, query):  # type: ignore[no-untyped-def]
            return self._r

        def build_context(self, results, max_context_length=4000):  # type: ignore[no-untyped-def]
            return "ctx"

    hits = [
        RetrievalResult(chunk_id="a", document_id="d1", content="demo", score=0.9, source="s.md", metadata={"demo": True}),
        RetrievalResult(chunk_id="b", document_id="d2", content="real", score=0.8, source="p.pdf", metadata={}),
    ]
    ctx = AgentExecutionContext(request_id="r", user_id="u", organization_id="o")
    out = RAGAgent(retrieval_service=Svc(hits)).execute({"query": "q"}, ctx)
    prov = {c["chunk_id"]: c["provenance"] for c in out.result["citations"]}
    assert prov == {"a": "synthetic-demo", "b": "organization-document"}


def _api_client(**settings_kwargs):
    from fastapi.testclient import TestClient

    from aegisforge.app import create_app
    from aegisforge.db.base import Base
    from aegisforge.db.session import get_engine

    get_engine.cache_clear()
    settings = Settings(_env_file=None, database_url="sqlite:///:memory:", secret_key="p" * 48, **settings_kwargs)
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    return TestClient(create_app(settings=settings))


def _run_research_request(client, intent):
    creds = {"email": "k@example.com", "password": "TestPass123!"}
    assert client.post("/api/v1/auth/register", json={**creds, "full_name": "K"}).status_code == 201
    h = {"Authorization": "Bearer " + client.post("/api/v1/auth/login", json=creds).json()["access_token"]}
    rid = client.post("/api/v1/requests", json={"intent": intent}, headers=h).json()["id"]
    resp = client.post(f"/api/v1/execution/requests/{rid}/execute", headers=h)
    assert resp.status_code == 200, resp.text
    return resp.json()


_INTENT = "Conduct enterprise knowledge research on the data access policy and summarize it with citations"


def test_production_end_to_end_never_returns_synthetic_or_invented_evidence(monkeypatch):
    """Whole API path in production mode for a brand-new org with zero documents."""
    prod = _prod(registration_enabled=True)
    monkeypatch.setattr(knowledge_tool, "get_settings", lambda: prod)
    client = _api_client(environment="production", debug=False, rate_limit_enabled=True, registration_enabled=True)
    body = repr(_run_research_request(client, _INTENT))
    for needle in ("synthetic-sample", "SYNTHETIC SAMPLE", "internal-policy/", "customer data requires manager approval", "last_reviewed': '20"):
        assert needle not in body, f"production leaked {needle!r}"


def test_development_end_to_end_marks_sample_evidence_as_synthetic(monkeypatch):
    dev = _s(environment="development")
    monkeypatch.setattr(knowledge_tool, "get_settings", lambda: dev)
    client = _api_client(environment="development")
    body = repr(_run_research_request(client, _INTENT))
    assert "synthetic-sample" in body and "SYNTHETIC SAMPLE" in body
    assert "internal-policy/" not in body
