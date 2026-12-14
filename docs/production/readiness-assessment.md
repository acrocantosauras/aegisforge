# Production Readiness Assessment (2026-12-05, Mission 4; test and CI status updated 2026-12-14)

The assessed work is merged into `main` (PR #1, squash commit `4789fe2`). CI passed on that commit. The verdict is unchanged.

**Release verdict: RELEASE CANDIDATE for a controlled pilot with deterministic providers. NOT READY for general production** until the P1 items in `gap-register.md` are closed in the target environment (real model evaluation, a production alert receiver, off-host backups). Nothing is promoted because a document or a passing test exists. Statuses: VERIFIED / PARTIALLY VERIFIED / NOT TESTED / FAIL / ACCEPTED RISK.

| # | Dimension | Status | Evidence | Why not higher |
|---|---|---|---|---|
| 1 | Authentication and security | VERIFIED (code), PARTIALLY VERIFIED (ops) | PyJWT HS256 pinned; token revocation via `token_version` + `/auth/logout`; production refuses weak secrets, debug, sample knowledge, bad delivery config; invitation tokens hashed, fragment-only | No MFA; no independent penetration test |
| 2 | Tenant isolation | PARTIALLY VERIFIED | Tenant suites on real Redis/PostgreSQL; retrieval leakage 0; cross-org admin → 404 | Not an exhaustive audit |
| 3 | Authorization and onboarding | VERIFIED | Full browser run against a production-mode API with real (sandbox) SMTP; 3 defects found and fixed with tests | Platform admin has no MFA; production SMTP relay with TLS/auth untested |
| 4 | Backend correctness | VERIFIED | **Full suite on a clean export of the final branch tip: 995 passed, 141 skipped (integration-gated)**; all 9 integration files run in CI against PostgreSQL and Redis service containers; ruff and mypy pass in CI | — |
| 5 | Frontend correctness | VERIFIED | 126 vitest, tsc, ESLint, production build exit 0 (frontend CI job passes); onboarding exercised in a browser | Browser run used `next dev` (production build correctly refuses a loopback API URL) |
| 6 | Distributed reliability | VERIFIED | Cancellation boundaries raced on real infra; side-effect ledger (8 duplicates → 1 execution) | In-flight external calls are not preempted (documented, reported honestly) |
| 7 | Workflow execution | VERIFIED (deterministic providers) | E2E workflow completed through API → Redis → worker during the trace check | Real-model behaviour untested |
| 8 | RAG and evidence integrity | VERIFIED (deterministic) | Typed retrieval errors everywhere incl. `count()`; answerability gate 32/32 unanswerable; citations 100% valid | Real embedding provider uncalibrated (gate disables itself with a warning) |
| 9 | AI quality | NOT TESTED | API key set aside by owner | No real-model evidence |
| 10 | Observability and alerting | VERIFIED (metrics, tracing), PARTIALLY VERIFIED (alerting) | Live trace: 100 spans, api+worker, 1 trace id, no sensitive values, one server span per request; 17+ alert rules; Alertmanager config passes amtool | Alert delivery verified end to end to a local webhook (firing 136 s, resolved 11 s); production receiver not chosen; Jaeger in-memory only |
| 11 | Backup and DR | PARTIALLY VERIFIED | Encrypted backup + restore drills; schedule templates; measured 100k-scale restore 274 s tuned / 565 s default, vectors identical | Off-host copy, KMS, PITR not configured (deployment decisions) |
| 12 | Performance | PARTIALLY VERIFIED | Repeated runs at concurrency 2/4/8, 0 errors | Small host, deterministic providers, no knee |
| 13 | Supply chain and deployment | VERIFIED (image), PARTIALLY VERIFIED (deploy) | rc6 `sha256:f214baa81adc…`: closure = 71 pinned packages, pip-audit clean, SBOM, Trivy 0 Python / 0 CRITICAL / 0 fixable; postgres/redis pinned by digest; migrations up/down/up on PostgreSQL. rc6 was built before the merge; CI builds the images but `verify_image.sh` has not been re-run on the merged commit | 193 unfixed OS CVEs (ACCEPTED RISK until upstream fix); TLS/DNS and production compose untested |

## Independent verdict

The code-level release blockers from Missions 1–4 are closed with regression tests on real infrastructure, the shipped image is reproducible and scanned, and an operator can now follow one request across API and worker. What remains is mostly **environment work that cannot be done or proven on this laptop**: a real model and its calibration, a production alert destination, and off-host encrypted backups with key management. Onboarding, SMTP delivery and the alert pipeline have now been proven end to end locally. A pilot with deterministic providers, a small trusted user group and manual alert checks is defensible; a general production launch is not until those P1 items are closed and re-verified there.
