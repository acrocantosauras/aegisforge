# Observability and Alerting Guide

Status key: VERIFIED / PARTIALLY VERIFIED / NOT TESTED / FAIL. Evidence date 2026-11-17, local Docker stack (`docker-compose.yml` + observability files).

## What is deployed

| Component | Port (host) | Evidence |
|---|---|---|
| API `/metrics` (Prometheus client) | 8000 | VERIFIED: scraped, target `up` |
| Workers `/metrics` (one per worker) | 9100 (internal) | VERIFIED: both workers scraped, target `up`; worker-only families (claims, recoveries, checkpoint latency) present |
| OTel collector (self metrics) | 18888 (internal) | VERIFIED: target `up` |
| Prometheus | 9090 | VERIFIED: 4 targets up, 17 alert rules loaded |
| Grafana | 3001 | PARTIALLY VERIFIED: dashboards are provisioned from `observability/grafana/dashboards/*.json` |
| Alertmanager | none | **NOT PRESENT.** `GET /api/v1/alertmanagers` returns no active or dropped Alertmanagers |

## Dashboards (infrastructure, queue, system, workers)

Static check: all 64 query expressions across the 4 dashboards reference metric families that exist (API, worker or Prometheus label-name list). This does **not** prove panels render data; that needs traffic and a browser look (NOT TESTED).

## Alert rules (`observability/alert-rules.yml`, validated with `promtool check rules`: 17 rules)

Existing: RedisUnavailable, PostgreSQLUnavailable, HighAPIErrorRate, StuckJobsDetected, ExcessiveCheckpointResumes, HighTaskResumeSkipRate, QueueGrowthSustained, HighJobFailureRate, ExcessiveJobAge, RepeatedJobRecovery, HighTerminalFailureRate, WidespreadToolDegradation, NoHealthyWorkers, WorkerHeartbeatFailures, WorkerRegistrationStorm.

Added this session: `APIDown` (`up{job="aegisforge-api"} == 0` for 2m, critical) and `HighAPILatencyP95` (p95 over 2 s for 10 m, warning). The 2 s threshold is a placeholder, **not** a measured SLO.

**Alert delivery pipeline VERIFIED (2026-12-05 drill, `test_output/alert_drill/`)**: Prometheus with these rules → Alertmanager (this template plus a webhook receiver) → local webhook; `APIDown` firing delivered 136 s after the target stopped, resolved 11 s after it returned. Still to do in production: a real receiver and the compose wiring below. Previous note:  Without Alertmanager (or another receiver) alerts fire only inside Prometheus. A configuration template is provided at `observability/alertmanager.yml.example` (routing, grouping, an inhibit rule for `APIDown`, and commented receiver examples using secret **files**). It is intentionally **not wired**: no real notification destination exists, and Alertmanager without one would only make alerts look routed. The template **passes `amtool check-config`** (2026-12-05). Exact missing configuration: one receiver (webhook, email/SMTP or PagerDuty) with its secret file, an Alertmanager service in compose, the `alerting.alertmanagers` block in `prometheus.yml`, and a delivered-and-resolved test alert. To close this: add an Alertmanager service, point `prometheus.yml` `alerting.alertmanagers` at it, define a receiver (email/Slack/PagerDuty), and fire a test alert end to end.

## Not covered by any alert today

Resource exhaustion (container memory/CPU, DB connections), LLM provider outage, certificate expiry. No exporter for PostgreSQL or Redis exists, so database and Redis health are inferred from application-level metrics only (`RedisUnavailable`/`PostgreSQLUnavailable` rules).

## Tracing (2026-12-05: VERIFIED on the dev stack)

- Implementation: `src/aegisforge/observability/otel.py`. No-op unless `OTEL_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT` are set. Spans: HTTP server (pure ASGI `TracingMiddleware`, route template not concrete path), `worker.job`, `workflow.node <name>`, `agent.execute`, `tool.execute`, `rag.retrieve`, `llm.request`, `db.<verb> <table>`.
- Context crosses the Redis queue in `ExecutionJob.trace_context` (W3C) and thread pools via `bind_context`.
- Sanitization: an allow-list of scalar attributes; errors record the exception **type** only; SQL spans record verb and table, never statements or parameters; query strings and headers are never recorded.
- FastAPI >= 0.16x ships its own auto-telemetry that creates a second, unsanitized server span (it records `url.query`). `app.py` disables it when the installed FastAPI supports the `telemetry` argument; `tests/test_tracing_otel.py::test_exactly_one_server_span_per_request` guards this.
- Backend: collector exports to Jaeger (`jaegertracing/all-in-one:1.62.0`, UI `127.0.0.1:16686`, compose profile `observability`). In-memory storage: dev only.
- Evidence: `scripts/trace_e2e_check.py` on the rebuilt stack (`test_output/overnight4/trace_e2e_rc6.json`): one trace id, 100 spans (api 10, worker 90), all expected span kinds, 0 spans without a parent, 0 sensitive values (token, password, intent canary, email, "Bearer"), exactly one server span per HTTP request. RESULT: PASS.
- Known: the collector logged Jaeger export `DeadlineExceeded` retries under load on this host (G-34).

## Sensitive data in telemetry

Not audited end to end. Code comments state prompts/tokens are not logged and the worker logs its Redis URL with credentials masked (observed `redis://***:***@redis:6379/0`). A systematic scan of logs and spans for secrets or prompt text is NOT TESTED.

## Troubleshooting quick reference

- API unhealthy: `curl 127.0.0.1:8000/api/v1/health` (liveness) and `/api/v1/ready` (dependencies; returns 503 when Redis or the DB is unreachable).
- Jobs not progressing: check `queue_depth`, `active_workers`, `claim_expirations_total`, `jobs_recovered_total` on the workers dashboard.
- Use `127.0.0.1` instead of `localhost` on Windows hosts; `localhost` can add about 8 s per connection.
