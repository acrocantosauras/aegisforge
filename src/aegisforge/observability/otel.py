"""OpenTelemetry distributed tracing for AegisForge.

Design rules (security first):

* **One choke point for span data.**  Every span in the application is created with
  :func:`start_span`, which accepts only allow-listed *scalar* attributes, drops any
  attribute whose key looks sensitive, truncates strings and never accepts headers,
  bodies, prompts, document content, SQL text or query strings.  Instrumented code
  passes identifiers and counts (ids, tool names, statuses, result counts), nothing else.
* **Errors record the exception TYPE only**, never the message or stack, because
  messages can embed secrets or document text.
* **No-op by default.**  Without ``OTEL_ENABLED=true`` and an OTLP endpoint no provider
  is installed and every helper is a cheap no-op; tracing can never break a request.
* **Context crosses the queue.**  :func:`inject_context` / :func:`extract_context`
  carry the W3C ``traceparent`` inside the queued job so worker spans join the API trace.
"""
from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import SpanKind, Status, StatusCode

logger = logging.getLogger(__name__)

_TRACER_NAME = "aegisforge"
_MAX_STR = 200
# Attribute keys containing any of these fragments are dropped, whatever the value.
_SENSITIVE = (
    "authorization", "cookie", "token", "password", "passwd", "secret", "api_key", "apikey", "credential",
    "prompt", "content", "body", "payload", "statement", "query", "text", "email", "header", "param",
)
# Explicit allow-list of key prefixes the application uses.
_ALLOWED_PREFIXES = ("http.", "aegis.", "db.", "rag.", "tool.", "agent.", "workflow.", "worker.", "llm.", "queue.", "error.")

_lock = threading.Lock()
_provider: TracerProvider | None = None
_enabled = False


def tracing_enabled() -> bool:
    return _enabled


def _clean(attributes: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        lowered = key.lower()
        if not lowered.startswith(_ALLOWED_PREFIXES) or any(frag in lowered for frag in _SENSITIVE):
            continue
        if isinstance(value, bool | int | float):
            out[key] = value
        elif isinstance(value, str):
            out[key] = value[:_MAX_STR]
        # anything else (dicts, lists, bytes, objects) is dropped on purpose
    return out


def init_tracing(settings: Any, service_name: str, exporter: SpanExporter | None = None) -> bool:
    """Install the tracer provider once.  Returns True when tracing is active.

    ``exporter`` is for tests (an in-memory exporter); production uses OTLP/HTTP.
    """
    global _provider, _enabled
    with _lock:
        if _enabled:
            return True
        endpoint = (getattr(settings, "otel_exporter_otlp_endpoint", "") or "").strip()
        if not getattr(settings, "otel_enabled", False) or (not endpoint and exporter is None):
            return False
        try:
            if exporter is None:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces", timeout=5)
            resource = Resource.create({
                "service.name": service_name,
                "service.version": getattr(settings, "app_version", "0.1.0"),
                "deployment.environment": getattr(settings, "environment", ""),
            })
            sampler = ParentBased(TraceIdRatioBased(float(getattr(settings, "otel_sample_ratio", 1.0))))
            provider = TracerProvider(resource=resource, sampler=sampler)
            provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
            trace.set_tracer_provider(provider)
            _provider, _enabled = provider, True
            logger.info("Tracing enabled for %s", service_name)
            return True
        except Exception:
            logger.exception("Could not initialize tracing; continuing without it")
            return False


def shutdown_tracing() -> None:
    global _provider, _enabled
    with _lock:
        if _provider is not None:
            try:
                _provider.force_flush(timeout_millis=5000)
                _provider.shutdown()
            except Exception:  # noqa: S110 - telemetry must never change or break execution
                pass
        _provider, _enabled = None, False


@contextmanager
def start_span(name: str, attributes: dict[str, Any] | None = None, kind: SpanKind = SpanKind.INTERNAL) -> Iterator[Any]:
    """Start a span as the current span.  Safe no-op when tracing is disabled."""
    tracer = trace.get_tracer(_TRACER_NAME)
    with tracer.start_as_current_span(name, kind=kind, attributes=_clean(attributes), record_exception=False,
                                      set_status_on_exception=False) as span:
        yield span


def set_attributes(span: Any, attributes: dict[str, Any]) -> None:
    for key, value in _clean(attributes).items():
        span.set_attribute(key, value)


def set_error(span: Any, exc: BaseException) -> None:
    """Mark the span failed, recording only the exception type."""
    span.set_attribute("error.type", type(exc).__name__)
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def inject_context() -> dict[str, str]:
    """W3C trace context of the current span, for storing in a queued job."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return {k: v for k, v in carrier.items() if k in ("traceparent", "tracestate")}


def extract_context(carrier: dict[str, str] | None) -> Any:
    return propagate.extract(carrier or {})


@contextmanager
def use_context(ctx: Any) -> Iterator[None]:
    token = otel_context.attach(ctx)
    try:
        yield
    finally:
        otel_context.detach(token)


# --------------------------------------------------------------------------- database
_SQL_VERB = re.compile(r"^\s*(\w+)", re.DOTALL)
_SQL_TABLE = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+\"?(\w+)", re.IGNORECASE)
_instrumented: set[int] = set()


def instrument_engine(engine: Any) -> None:
    """Create a child span per statement.  Records verb and table only, never SQL text or parameters."""
    if id(engine) in _instrumented:
        return
    _instrumented.add(id(engine))
    from sqlalchemy import event

    spans: dict[int, Any] = {}

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if not _enabled:
            return
        try:
            m_verb, m_table = _SQL_VERB.match(statement), _SQL_TABLE.search(statement)
            verb = (m_verb.group(1) if m_verb else "SQL").upper()
            table = m_table.group(1) if m_table else ""
            cm = start_span(f"db.{verb.lower()} {table}".strip(),
                            {"db.operation": verb, "db.sql.table": table, "db.system": engine.dialect.name}, SpanKind.CLIENT)
            spans[id(cursor)] = (cm, cm.__enter__())
        except Exception:  # noqa: S110 - telemetry must never change or break execution
            pass

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        item = spans.pop(id(cursor), None)
        if item:
            try:
                item[0].__exit__(None, None, None)
            except Exception:  # noqa: S110 - telemetry must never change or break execution
                pass

    @event.listens_for(engine, "handle_error")
    def _error(exception_context):  # type: ignore[no-untyped-def]
        # Never raise from here: an exception in this hook would REPLACE the original
        # database error (e.g. turn an expected IntegrityError into an AttributeError).
        try:
            cursor = getattr(exception_context, "cursor", None)
            item = spans.pop(id(cursor), None) if cursor is not None else None
            if item:
                set_error(item[1], exception_context.original_exception)
                item[0].__exit__(None, None, None)
        except Exception:  # noqa: S110 - telemetry must never change or break execution
            pass


def bind_context(fn: Any) -> Any:
    """Wrap ``fn`` so it runs under the OpenTelemetry context captured NOW.

    ThreadPoolExecutor does not propagate OpenTelemetry context; without this, spans
    created in worker threads would start unrelated traces.  Only the trace context is
    carried over (not other context variables).
    """
    captured = otel_context.get_current()

    def runner(*args: Any, **kwargs: Any) -> Any:
        token = otel_context.attach(captured)
        try:
            return fn(*args, **kwargs)
        finally:
            otel_context.detach(token)

    return runner


_SKIP_PATHS = ("/metrics", "/api/v1/health", "/api/v1/ready")


class TracingMiddleware:
    """Pure-ASGI server-span middleware.

    Records method, route TEMPLATE and status only: no headers, query string, body or
    path parameters.  Joins an incoming W3C ``traceparent`` if present.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or not _enabled or scope.get("path", "").startswith(_SKIP_PATHS):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])
                   if k.decode("latin-1").lower() in ("traceparent", "tracestate")}
        method = scope.get("method", "GET")
        status_holder = {"code": 0}

        async def send_wrapper(message: Any) -> None:
            if message.get("type") == "http.response.start":
                status_holder["code"] = message.get("status", 0)
            await send(message)

        with use_context(extract_context(headers)), start_span(f"HTTP {method}", {"http.request.method": method}, SpanKind.SERVER) as span:
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception as exc:
                set_error(span, exc)
                raise
            finally:
                route = scope.get("route")
                template = getattr(route, "path", None) or "unmatched"
                # The matched route may not include the router's mount prefix; restore it
                # from the real path so the name is the full, low-cardinality template.
                if template != "unmatched":
                    path = scope.get("path", "")
                    static = template.split("{", 1)[0].rstrip("/")
                    idx = path.find(static) if static else -1
                    if idx > 0:
                        template = path[:idx] + template
                span.update_name(f"{method} {template}")
                set_attributes(span, {"http.route": template, "http.response.status_code": status_holder["code"]})
                if status_holder["code"] >= 500:
                    span.set_status(Status(StatusCode.ERROR, "server error"))
