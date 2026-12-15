# AegisForge

**A multi-tenant platform for running AI agents on private company knowledge, with the controls an enterprise asks for: tenant isolation, permissions, human approval, evidence-backed answers, audit trails and observability.**

A user asks a question. AegisForge plans the work, retrieves only what that user is allowed to see, runs agents and tools under deny-by-default permissions, writes a cited answer from the retrieved text (or says it can't), checks the result, and records every step.

![license](https://img.shields.io/badge/license-MIT-blue) ![python](https://img.shields.io/badge/python-3.12-blue) ![stack](https://img.shields.io/badge/FastAPI%20%7C%20LangGraph%20%7C%20PostgreSQL%20%7C%20pgvector%20%7C%20Redis%20%7C%20Next.js-informational)

> **Status: release candidate for a controlled pilot, not general production.** See [What is verified, and what is not](#what-is-verified-and-what-is-not).

## Screenshots

![Demo: knowledge base, asking a question, task graph, cited answer](docs/images/demo.gif)

Captured from a real run on a clean stack with the synthetic demo corpus, using Gemini for embeddings and the answer step (free tier). The question was *"What are the data retention and deletion requirements for regulated event data?"*

| | |
|---|---|
| ![Knowledge base with indexed demo documents](docs/images/knowledge.png) **Knowledge**: documents are chunked, embedded and tenant-scoped. | ![Execute page with a request typed in](docs/images/execute.png) **Execute**: submit a request to the planner. |
| ![Task graph: RAG then synthesis, both completed](docs/images/task-graph.png) **Task graph**: planned waves, per-task status and timing. | ![Grounded answer with citations and workflow evaluation scores](docs/images/grounded-answer.png) **Answer**: cited text, evidence, and planning/collaboration/final-response scores. |

Known limit: retrieval judges one question against one chunk at a time, so the planner is told to split multi-topic and comparison requests into one short retrieval per topic and per compared item. With that, the flagship vendor-comparison question gets a cited answer (4 of 4 runs against Gemini on the synthetic demo corpus, which is a small sample), and questions with no supporting documents are still declined. A model planner can still split a request badly, and with the built-in (non-LLM) providers I saw that question declined; that was not re-tested after these changes.

## Architecture

```mermaid
flowchart LR
    U["Browser<br/>Next.js frontend"] -->|"HTTPS + JWT"| API["FastAPI API<br/>auth, tenancy, roles"]
    API --> PG[("PostgreSQL<br/>+ pgvector")]
    API -->|"enqueue job"| R[("Redis<br/>job queue, rate limits")]
    R --> W["Workers 1..n"]
    W --> WF["LangGraph workflow<br/>checkpointed in PostgreSQL"]
    WF --> PG
    WF -->|"plan, answer, critique"| LLM["LLM provider<br/>OpenAI-compatible or Anthropic"]
    WF -->|"embeddings"| EMB["Embedding provider"]
    WF -->|"permission checked"| TOOLS["Tools and MCP servers"]
    API -.->|"traces"| OTEL["OpenTelemetry collector"]
    W -.->|"traces"| OTEL
    OTEL --> JAEGER["Jaeger"]
    API -.->|"/metrics"| PROM["Prometheus"]
    PROM --> AM["Alertmanager"]
    PROM --> GRAF["Grafana"]
```

### How one request is answered

```mermaid
flowchart TD
    Q["User question"] --> P["Planner<br/>LLM plan or deterministic fallback, validated"]
    P --> G["Task graph<br/>dependencies, retries, timeouts"]
    G --> RAG["Retrieval task<br/>tenant-scoped hybrid search + answerability gate"]
    G --> RES["Research task<br/>tools and MCP, permission checked"]
    RAG --> AN["Analysis<br/>evidence quality, conflicts"]
    RES --> AN
    AN --> SY["Synthesis<br/>cited answer from retrieved passages, or declines"]
    SY --> EV["Evaluation<br/>deterministic checks + LLM critic"]
    EV -->|passed| OK["Answer with citations and audit trail"]
    EV -->|rejected| NO["Reported as failed, evidence kept"]
    G -.->|"risky tool"| AP["Pause for human approval, then resume"]
```

## What it does

- **Planning and orchestration.** An LLM (or a deterministic fallback) produces a validated task graph that runs in dependency order with bounded parallelism, per-task retries and timeouts. State is checkpointed so runs survive restarts and can pause for approval.
- **Retrieval you can trust.** Document ingestion, hybrid vector + keyword search with rank fusion, an answerability gate that declines questions the documents can't answer, and typed retrieval errors (a failed search is never reported as "no results").
- **Grounded answers.** The answer is written only from retrieved passages, with citations. If the passages don't support an answer, it says so. If the model is unavailable, it falls back to quoting the passages.
- **Multi-tenancy and access control.** Invitation-only onboarding, organizations and roles, tenant-scoped queries everywhere, JWT with server-side revocation, and an audit trail.
- **Safe tool use.** Deny-by-default tool and MCP permissions, risk levels taken from operator config (never from the model), human approval for risky actions, and an idempotent side-effect ledger so a retry cannot repeat an email or payment.
- **Operations.** Queued cancellation, OpenTelemetry tracing across API and worker, Prometheus metrics and alert rules, encrypted backup and restore scripts, and a hardened container image with a verified supply chain.

## What is verified, and what is not

Statuses follow the project's vocabulary: VERIFIED, PARTIALLY VERIFIED, NOT TESTED. Evidence and limits are in [`docs/production/`](docs/production/readiness-assessment.md).

| Area | Result | Limit |
|---|---|---|
| Backend tests | **1,015 passed**, 141 skipped (the skipped ones need real PostgreSQL/Redis) | |
| Frontend tests | 126 passed, plus type-check and lint | |
| CI | All 9 jobs pass: backend quality (lint, types, unit tests), frontend, four integration jobs against real PostgreSQL and Redis, fresh migration, two image-build jobs | |
| Real-model answers | **28/28** correct, cited answers over 4 runs (4 answerable and 3 unanswerable questions, Gemini free tier) | One short synthetic document. Output varies between runs. |
| Retrieval with real embeddings | Recall 0.98 (paraphrases 0.94); 32 of 32 unanswerable queries declined; no cross-tenant or deleted-document results | 76 synthetic queries; gate calibrated on a small set |
| Retrieval on real documents | Recall@5 0.75 (95% CI 0.63 to 0.88) and 22 of 22 unanswerable questions declined, with the shipped gate; the gate is sensitive to its threshold | 7 licence texts, 62 author-written questions, Gemini embeddings only. See [real-document evaluation](docs/real-document-evaluation.md) |
| Container image | 71 pinned packages, pip-audit clean, SBOM, 0 fixable or critical findings | 193 unfixed OS-package CVEs accepted until upstream fixes |
| Tracing | One trace followed across API and worker: 100 spans, no sensitive values | In-memory Jaeger only |
| Backup and restore | Restore of 100k vectors measured at 274 s (tuned) | No off-host copy, key management or point-in-time recovery |
| Load | Concurrency 2, 4 and 8, 0 errors | Small host, deterministic providers, the limit was not found |
| **Not tested** | OpenAI models, real multi-document data, TLS and DNS, a production email relay, a real alert receiver, MFA, an independent penetration test | See the [gap register](docs/production/gap-register.md) |

## Quick start

Needs Python 3.12+, Node 20+ and Docker. The defaults use built-in deterministic providers, so **no API key is needed**.

```bash
git clone https://github.com/acrocantosauras/aegisforge.git
cd aegisforge
cp .env.example .env                  # then set SECRET_KEY to a long random value
docker compose --profile full up --build   # API, 2 workers, PostgreSQL, Redis, frontend
```

The API is at <http://localhost:8000> (docs at `/docs`) and the frontend at <http://localhost:3000>. Add `--profile observability` for Jaeger, Prometheus and Grafana.

To load the demo data and try the flagship scenario (a vendor evaluation against internal policy):

```bash
python scripts/seed_demo.py --email <your email>
```

For development without Docker for the app itself:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
docker compose up -d postgres redis   # .env.example already points DATABASE_URL and REDIS_URL at these
alembic upgrade head
uvicorn aegisforge.app:app --reload     # API
python -m aegisforge.worker             # worker, in a second terminal
cd frontend && npm install && npm run dev
```

### Using a real model

Set these in `.env`. Any OpenAI-compatible service works; Anthropic is supported for chat.

```bash
LLM_PROVIDER=openai
LLM_API_KEY=...
LLM_MODEL=gpt-4o-mini
LLM_BASE_URL=https://api.openai.com/v1            # e.g. https://generativelanguage.googleapis.com/v1beta/openai for Gemini
EMBEDDING_PROVIDER=openai
EMBEDDING_API_KEY=...
EMBEDDING_MODEL=text-embedding-3-small
EMBEDDING_BASE_URL=https://api.openai.com/v1
EMBEDDING_DIMENSION=384                            # must match the vector column
```

The answerability gate must be calibrated for each embedding model (`python scripts/calibrate_retrieval.py`), then set `RAG_MIN_VECTOR_SCORE`, `RAG_MIN_TERM_COVERAGE` and `RAG_MIN_MATCHED_TERMS`. Until you do, the gate stays off for real providers and logs a warning. Retrieved passage text is sent to the model provider to write the answer; set `SYNTHESIS_LLM_ENABLED=false` to keep it local.

## Testing

```bash
pytest -q                       # backend unit tests
cd frontend && npm test         # frontend tests
```

The integration suites run against real PostgreSQL and Redis. They are destructive, so they refuse to run unless you point them at disposable services:

```bash
AEGISFORGE_INTEGRATION_TESTS=true AEGISFORGE_TEST_INFRA_DISPOSABLE=true \
AEGISFORGE_TEST_DATABASE_URL=postgresql+psycopg://USER:PASS@127.0.0.1:5440/aegisforge_test \
AEGISFORGE_TEST_REDIS_URL=redis://127.0.0.1:6390/0 \
pytest -q tests/integration
```

## Project layout

```
src/aegisforge/
  api/           FastAPI routes: auth, organizations, requests, execution, documents, approvals, audit, workflows
  agents/        planner, LLM planner, research, RAG, analysis, synthesis
  workflows/     LangGraph graph, dependency scheduler, checkpoints
  rag/           ingestion, embeddings, vector stores, hybrid retrieval, answerability gate
  tools/, mcp/   tool registry, side-effect ledger, MCP adapter and lifecycle
  auth/, services/, db/   roles, onboarding, models and sessions
  observability/ OpenTelemetry tracing, Prometheus metrics
frontend/        Next.js app: dashboard, execution workspace, documents, approvals, organization admin
alembic/         database migrations
deploy/          backup timers, Kubernetes CronJob, Alertmanager overlay
docs/            ADRs, runbooks, and docs/production/ (readiness, gaps, deploy checklist)
```

## Documentation

- [Production readiness assessment](docs/production/readiness-assessment.md) and [gap register](docs/production/gap-register.md)
- [Retrieval evaluation on real documents](docs/real-document-evaluation.md), [AI evaluation report](docs/production/ai-evaluation-report.md) and [observability guide](docs/production/observability-guide.md)
- [Deployment guide](docs/production/deployment-guide.md), [deployer checklist](docs/production/DEPLOYER_CHECKLIST.md), [backup and restore runbook](docs/production/backup-restore-runbook.md)
- [Side-effect safety](docs/production/side-effect-safety.md) and [performance baseline](docs/production/performance-baseline.md)
- Architecture decisions: [ADR 0001](docs/adr/0001-modular-monolith.md), [ADR 0002](docs/adr/0002-agent-tool-workflow-execution.md), [ADR 0003](docs/adr/0003-combined-phase3-rag-planner-mcp-async-approval.md)
- [Flagship demo walkthrough](docs/phase10-flagship-demo.md) and the original [phase-by-phase history](docs/PROJECT_HISTORY.md)

## License

MIT. See [LICENSE](LICENSE).
