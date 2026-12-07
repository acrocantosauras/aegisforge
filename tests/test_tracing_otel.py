"""Distributed tracing: real spans, cross-thread and cross-queue propagation, and no sensitive data."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from aegisforge.config import Settings
from aegisforge.observability import otel

EXPORTER = InMemorySpanExporter()
SECRET_PASSWORD = "Hunter2-Secret-Pass!"
SECRET_INTENT = "CONFIDENTIAL-INTENT merger with Globex for 42 million"


@pytest.fixture(scope="module", autouse=True)
def tracing():
    settings = Settings(_env_file=None, database_url="sqlite:///:memory:", secret_key="x" * 40, otel_enabled=True,
                        environment="test")
    assert otel.init_tracing(settings, "aegisforge-test", exporter=EXPORTER) is True
    yield
    # the global provider stays installed for the rest of the process; nothing to undo


def _spans():
    otel._provider.force_flush()
    return list(EXPORTER.get_finished_spans())


@pytest.fixture(autouse=True)
def clear():
    otel._provider.force_flush()
    EXPORTER.clear()
    yield


def test_sanitizer_keeps_only_allowlisted_scalar_attributes():
    with otel.start_span("unit", {
        "aegis.request_id": "r-1", "aegis.big": "a" * 500, "http.request.header.authorization": "Bearer s3cret",
        "aegis.prompt": "do secret things", "llm.api_key": "sk-123", "rag.content": "document body", "random.key": "x",
        "aegis.obj": {"nested": 1}, "db.statement": "SELECT * FROM users WHERE password='p'", "tool.name": "mail.send",
    }):
        pass
    (span,) = _spans()
    attrs = dict(span.attributes)
    assert attrs == {"aegis.request_id": "r-1", "aegis.big": "a" * 200, "tool.name": "mail.send"}


def test_errors_record_type_only_never_the_message():
    with pytest.raises(ValueError), otel.start_span("boom") as span:
        try:
            raise ValueError(f"password={SECRET_PASSWORD}")
        except ValueError as exc:
            otel.set_error(span, exc)
            raise
    (s,) = _spans()
    assert s.status.status_code.name == "ERROR" and dict(s.attributes)["error.type"] == "ValueError"
    assert SECRET_PASSWORD not in json.dumps([str(e.attributes) for e in s.events]) + str(s.status.description)


def _client():
    from tests.test_security_phase42 import _make_app

    return _make_app()


def test_api_request_produces_server_span_with_route_template_and_db_children():
    client, settings = _client()
    from tests.test_security_phase42 import _user

    token = _user(client, settings, "trace@test.com", "T")
    EXPORTER.clear()
    rid = client.post("/api/v1/requests", json={"intent": SECRET_INTENT}, headers={"Authorization": f"Bearer {token}"}).json()["id"]
    client.get(f"/api/v1/requests/{rid}?debug=1", headers={"Authorization": f"Bearer {token}"})
    spans = _spans()
    servers = [s for s in spans if s.kind == trace.SpanKind.SERVER]
    names = {s.name for s in servers}
    assert {"POST /api/v1/requests", "GET /api/v1/requests/{request_id}"} <= names, names
    get_span = next(s for s in servers if s.name.startswith("GET"))
    assert dict(get_span.attributes)["http.route"] == "/api/v1/requests/{request_id}"
    assert dict(get_span.attributes)["http.response.status_code"] == 200
    db_children = [s for s in spans if s.name.startswith("db.") and s.context.trace_id == get_span.context.trace_id]
    assert db_children, "database statements should appear as child spans"
    blob = json.dumps([dict(s.attributes) for s in spans])
    assert rid not in json.dumps([s.name for s in servers]), "route template, not concrete path"
    for secret in (token, SECRET_INTENT, "debug=1", "Bearer"):
        assert secret not in blob



def test_exactly_one_server_span_per_request():
    """Newer FastAPI/Starlette auto-instrument when a tracer provider exists; that
    duplicate (unsanitized: it records url.query) must stay disabled."""
    client, _ = _client()
    client.get("/api/v1/requests?secret_query=1")
    servers = [s for s in _spans() if s.kind == trace.SpanKind.SERVER]
    assert len(servers) == 1, [s.name for s in servers]
    assert "secret_query" not in json.dumps([dict(s.attributes) for s in _spans()])

def test_incoming_traceparent_is_joined():
    client, _ = _client()
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    client.get("/api/v1/requests", headers={"traceparent": parent})
    server = next(s for s in _spans() if s.kind == trace.SpanKind.SERVER)
    assert format(server.context.trace_id, "032x") == "0af7651916cd43dd8448eb211c80319c"
    assert format(server.parent.span_id, "016x") == "b7ad6b7169203331"


def test_health_and_metrics_are_not_traced():
    client, _ = _client()
    client.get("/api/v1/health")
    client.get("/metrics")
    assert not [s for s in _spans() if s.kind == trace.SpanKind.SERVER]


def test_trace_context_crosses_the_queue_into_the_worker_span(tmp_path, monkeypatch):
    from aegisforge.db.base import Base
    from aegisforge.db.models import RequestModel, UserModel
    from aegisforge.db.session import get_engine, get_session_factory
    from aegisforge.domain.models import ExecutionJob
    from aegisforge.worker import _create_job_handler

    settings = Settings(_env_file=None, environment="test", database_url=f"sqlite:///{tmp_path / 'w.db'}", secret_key="x" * 40)
    get_engine.cache_clear()
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    with get_session_factory(settings)() as s:
        s.add(UserModel(id="u", organization_id="o", email="w@example.com", password_hash="x", full_name="W"))
        s.add(RequestModel(id="r1", organization_id="o", requested_by="u", intent=SECRET_INTENT))
        s.commit()
    monkeypatch.setattr("aegisforge.workflows.langgraph_workflow.execute_workflow",
                        lambda **kw: {"status": "completed", "final_result": {}, "errors": []})

    with otel.start_span("api.enqueue") as api_span:
        carrier = otel.inject_context()  # what the API route stores on the job
    assert "traceparent" in carrier
    job = ExecutionJob(job_id="j1", request_id="r1", workflow_id="wf1", organization_id="o", trace_context=carrier)
    job = ExecutionJob.model_validate_json(job.model_dump_json())  # survives the Redis JSON round trip
    _create_job_handler(settings)(job)

    worker_span = next(s for s in _spans() if s.name == "worker.job")
    assert worker_span.context.trace_id == api_span.get_span_context().trace_id, "worker joins the API trace"
    assert dict(worker_span.attributes)["workflow.status"] == "completed"
    assert SECRET_INTENT not in json.dumps([dict(s.attributes) for s in _spans()])


def test_workflow_agents_tools_and_retrieval_share_one_trace_across_threads():
    from aegisforge.workflows.langgraph_workflow import execute_workflow

    class EmptyRetrieval:
        _policy = None

        def retrieve(self, query):
            from aegisforge.rag.retrieval import RetrievalService  # noqa: F401
            return []

        def build_context(self, results, max_context_length=4000):
            return ""

    from aegisforge.rag.embeddings import DeterministicEmbeddingProvider
    from aegisforge.rag.retrieval import RetrievalService
    from aegisforge.rag.vector_store import InMemoryVectorStore

    service = RetrievalService(DeterministicEmbeddingProvider(dimension=384), InMemoryVectorStore())
    with otel.start_span("test.root") as root:
        execute_workflow(request_id="req-trace", intent="Conduct enterprise knowledge research on " + SECRET_INTENT,
                         user_id="u", organization_id="org-t", retrieval_service=service)
    spans = _spans()
    tid = root.get_span_context().trace_id
    in_trace = [s for s in spans if s.context.trace_id == tid]
    names = {s.name for s in in_trace}
    assert any(n.startswith("workflow.node ") for n in names), names
    assert "agent.execute" in names and "tool.execute" in names and "rag.retrieve" in names, names
    orphans = [s.name for s in spans if s.context.trace_id != tid and s.name in ("agent.execute", "tool.execute", "rag.retrieve")]
    assert not orphans, f"spans lost their parent across threads: {orphans}"
    blob = json.dumps([dict(s.attributes) for s in spans])
    assert "CONFIDENTIAL-INTENT" not in blob and "Globex" not in blob


def test_disabled_tracing_is_a_no_op_in_a_fresh_process():
    code = (
        "from aegisforge.config import Settings\n"
        "from aegisforge.observability import otel\n"
        "s=Settings(_env_file=None, database_url='sqlite:///:memory:', secret_key='x'*40)\n"
        "assert otel.init_tracing(s,'svc') is False\n"
        "assert otel.init_tracing(Settings(_env_file=None, database_url='sqlite:///:memory:', secret_key='x'*40, otel_enabled=True),'svc') is False  # no endpoint\n"
        "with otel.start_span('x', {'aegis.a': 1}) as sp: pass\n"
        "assert not sp.is_recording()\n"
        "print('ok')\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-400:]
