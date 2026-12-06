# AegisForge Production Gap Register (updated 2026-12-05, Mission 4)

Status vocabulary: VERIFIED, PARTIALLY VERIFIED, NOT TESTED, FAIL, ACCEPTED RISK. Everything is **uncommitted** in the working tree. Priority: P0 blocks any release, P1 must be resolved or explicitly accepted before release, P2 should be scheduled. Evidence files are under `test_output/overnight4/`.

## Closed in Mission 4

| ID | Was | Gap and fix | Status |
|---|---|---|---|
| G-30 | P1 | **Hardened image.** Multi-stage Dockerfile, base pinned by digest (`python:3.12-slim@sha256:5b5fe805…`), binary wheels only, no compilers, `constraints-runtime.txt` (71 packages) enforced by a closure check inside the build, pip/ensurepip removed from the runtime stage, non-root uid 999. Final image **rc6** `sha256:f214baa81adc…` (417 MB, was 857 MB): `scripts/verify_image.sh` PASS. Closure equals constraints exactly, pip-audit clean, SBOM subject matches, Trivy: **0 Python findings, 0 CRITICAL, 0 fixable**; 193 OS findings (47 HIGH), all unfixed upstream (was 1,252 OS + 6 Python). | VERIFIED (scan); residual OS risk ACCEPTED RISK pending upstream fixes (see dependency-audit) |
| G-31 | P1 | **Distributed tracing.** OpenTelemetry SDK, sanitized allow-list span processor, W3C context carried through the Redis job (`trace_context`), spans for HTTP server, worker job, graph nodes, agents, tools, retrieval, LLM calls and SQL (verb + table only); Jaeger backend in compose (observability profile). Live end-to-end check on the rebuilt stack: one trace, **100 spans across api (10) and worker (90)**, no orphans, no token/password/intent/email in any tag. Duplicate server spans from FastAPI 0.163's built-in telemetry found and disabled (regression test: exactly one SERVER span per request, query string never recorded). | VERIFIED (dev stack) |
| G-08 (partial) | P1 | **No-answer handling.** Calibrated answerability gate (calibration set separate from the evaluation set). Held-out: unanswerable accuracy 32/32 (Wilson 0.89–1.00), leakage 0, citations 100% valid. | VERIFIED for the deterministic provider; real-model quality still NOT TESTED (G-08 stays open) |
| G-32 | P1 | **Duplicate side effects** on retry/redelivery. Side-effect ledger with idempotency keys; replay or fail-closed on uncertain outcomes; cancellation reports which side effects started. 12 unit + PostgreSQL concurrency test (8 duplicates → 1 execution). | VERIFIED |
| G-07 | P2 | **Token revocation/logout.** `users.token_version` + `tv` claim, `POST /auth/logout`, member removal revokes tokens, frontend sign-out calls the server. | VERIFIED (58 auth tests) |
| G-25 | P2 | Vector `count()` swallowed errors and returned 0. Now raises the typed retrieval error (unit test). | VERIFIED |
| G-17 (partial) | P1 | Alertmanager template validated with `amtool check-config`. | PARTIALLY VERIFIED: delivery still needs a real receiver |
| G-23 (partial) | P1 | **Backups/DR.** systemd timer + service, restore-drill timer, Kubernetes CronJob templates; **measured RTO inputs at 100k vectors + 100k checkpoints (495 MB DB):** dump 47–81 s, restore 274 s tuned (`maintenance_work_mem=512MB`, `shm_size` 1 GB) vs 565 s on defaults; HNSW rebuild dominates; `pg_restore -j4` gives no gain (308 s). Vectors identical after restore. | PARTIALLY VERIFIED: off-host copy, key management and PITR are deployment decisions, not tested |

| G-26 | P2 | **Browser run of onboarding** against a production-mode API (`ENVIRONMENT=production`, SMTP delivery) on disposable PostgreSQL/Redis, Next.js frontend: platform-admin sign-in, provision org, owner invitation emailed, accept via emailed link (token pre-filled from the fragment and removed from the address bar), owner sign-in, invite viewer (emailed), single-use (reuse 400), viewer `can_execute=false` and create-request 403, role change, member removal (their token then 401), invitation revoke, sign-out (old token 401). **Three defects found and fixed with tests:** owner invitation at provisioning was never delivered (now uses the configured delivery); a platform admin saw "Not found" and an unusable invite form (member management now requires a provisioned org); validation errors showed only "Request failed (422)" (now the field message). | VERIFIED (dev frontend server; see note in G-36) |
| G-21 | P1 | **SMTP delivery** verified against a real SMTP server (local Mailpit sandbox, `axllent/mailpit:v1.21`): owner and member invitations received with correct recipient, subject and link; API then omits the token. | VERIFIED (sandbox SMTP, no STARTTLS/auth); a production relay with TLS + auth still to be tested in the target environment |
| G-17 | P1 | **Alert delivery end to end**: disposable Prometheus v2.55.1 with the repo's `alert-rules.yml` + Alertmanager v0.28.1 with the repo template plus a local webhook receiver. Scrape target for `aegisforge-api` stopped → `APIDown` firing delivered after 136 s (2 m `for` + scrape/group); target restored → resolved delivered 11 s later. Evidence `test_output/alert_drill/`. | VERIFIED (pipeline); real destination (PagerDuty/Slack/email) is a deployment choice |

## Open

| ID | Pri | Gap | Recommended action |
|---|---|---|---|
| G-08 | P1 | No real LLM or semantic embedding model evaluated (the API key was set aside by the owner). Paraphrase recall with the default hash embedding is 0.0. | Configure a real embedding provider, run `scripts/calibrate_retrieval.py`, then `retrieval_eval_v2.py`; run a real-model workflow evaluation. |
| G-22 | P1 | Platform admin via operator script only (no MFA/rotation); migration tool never run on a real DB and does not move historical data. | Define admin procedure; decide data move policy. |
| G-23 | P1 | Off-host backup copy, key management, PITR/WAL archiving, backup-failure alerting not set up (by design: no uploads allowed here). | Choose storage + KMS in the target environment; run the drill there. |
| G-33 | P2 | 193 unfixed OS-package CVEs in the Debian base (47 HIGH, none fixable). | Rebuild weekly; re-run `verify_image.sh`; consider a distroless/Chainguard base. |
| G-34 | P2 | Jaeger export shows `DeadlineExceeded` retries under load on this host; Jaeger all-in-one stores in memory. | Use a persistent trace backend (Tempo/Jaeger+storage) sized for production; tune collector batch/timeout. |
| G-24 | P2 | Load test: deterministic providers only, max concurrency 8, no knee found. | Re-run on production-like hardware with real providers. |
| G-06 | P2 | Metrics collector is process-local. | Use Prometheus as the source of truth. |
| G-12 | P2 | `localhost` costs ~8 s per connection on this Windows host. | Use `127.0.0.1`. |
| G-13 | P2 | HEAD blob of `audit.py` ends with a stray CR. | Normalize in its own commit. |
| G-36 | P2 | The production frontend build refuses a loopback `NEXT_PUBLIC_API_URL` by design, so the local browser run used `next dev`. | Repeat the browser pass on the deployed production frontend. |
| G-37 | P1 | Production alert receiver not chosen; Alertmanager not yet added to the production compose. | Pick a destination, store its secret as a file, add the service and `alerting` block. |
| G-35 | P2 | ~~8 lint findings in old untracked scratch scripts~~ Fixed with `ruff --fix` (import order, one unused import) after owner confirmed they are disposable; `ruff check src scripts tests` is clean. | Closed. |
