# Deployment Guide

## Mission 4 additions (2026-12-05)

| Setting / change | Notes |
|---|---|
| `OTEL_ENABLED`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Tracing is off unless both are set. Compose wires api and workers to the collector; Jaeger runs in the `observability` profile (dev, in-memory). Use a persistent backend in production. |
| `POST /auth/logout`, `users.token_version` | Migration `20261205_tokver` (additive, default 0; old tokens remain valid as version 0). Logout and member removal revoke every token of that user. |
| `RAG_MIN_VECTOR_SCORE` and `rag_*` | The answerability gate is calibrated only for the deterministic provider; for a real embedding provider it is disabled with a warning until you set the threshold from `scripts/calibrate_retrieval.py`. |
| Image | Build with the repo Dockerfile (base pinned by digest, `constraints-runtime.txt`), then run `scripts/verify_image.sh` and keep its output with the release. Runtime image has no pip. |
| `POSTGRES_SHM_SIZE` | Default `1gb`; needed for HNSW index builds during restore. |
| Migration chain | `… 20261117_onboarding → 20261121_ledger → 20261205_tokver`, verified up/down/up on PostgreSQL. |

_Sections below are earlier history, kept for traceability._

Scope: how the repository's production compose file (`docker-compose.prod.yml`) is meant to be deployed, plus what changed in this release. Status labels apply to **this session's evidence**. The production compose stack itself was **not started this session**; earlier-phase evidence is recorded in `docs/deployment-checklist.md` and was not re-verified here.

## Topology (from `docker-compose.prod.yml`)

postgres (pgvector, no published port) and redis (password required, no published port); `api-migrate` (one-shot `alembic upgrade head`); `api`; workers; `frontend` (standalone Next.js); `caddy` (reverse proxy and TLS, config in `docker/Caddyfile`). Secrets come from the environment; required variables fail fast when missing (`POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `SECRET_KEY`, `CORS_ORIGINS`).

## Configuration added or changed in this release

| Setting (env var) | Default | Effect |
|---|---|---|
| `REGISTRATION_ENABLED` | unset = closed in production, open in development/test | Public `POST /auth/register`. Closed means 403 and users join only through invitations. |
| `SAMPLE_KNOWLEDGE_ENABLED` | unset = served only outside production | The built-in `knowledge.search` sample base contains **invented** policy text (now labelled synthetic). It is never served in production, and **production refuses to start** if this is `true`. |
| `INVITATION_EXPIRY_HOURS` | 72 (1 to 720) | Invitation lifetime. |
| `INVITATION_DELIVERY` | `none` | `none` (the API returns a one-time token; share the link yourself), `smtp` (email), `file` (development-only outbox; production refuses to start with it). Unknown values, or `smtp` without `SMTP_HOST` and `SMTP_FROM`, stop a production process from starting. |
| `SMTP_HOST` `SMTP_PORT` `SMTP_USERNAME` `SMTP_PASSWORD` `SMTP_FROM` `SMTP_STARTTLS` | empty / 587 / true | SMTP settings. **Delivery was tested with a mock only; test against a real server first.** Supply the password from a secret store. |
| `PUBLIC_APP_URL` | `http://localhost:3000` | Base URL used in invitation links (`<url>/accept-invitation#token=...`). The token is in the URL **fragment** so it never reaches servers, proxies or Referer headers. |

Existing production refusals still apply: the app will not start with a weak `SECRET_KEY`, `DEBUG=true`, or a placeholder secret when `ENVIRONMENT=production`. The JWT library is now PyJWT (HS256 only, algorithm pinned); `SECRET_KEY` must be at least 32 characters in production.

## Building the image

`Dockerfile` is multi-stage: compilers and build headers exist only in the builder stage; the runtime stage applies available Debian security updates and upgrades pip. Python dependencies are installed with `-c constraints-runtime.txt`, the audited closure (62 packages) of the previous image, so two builds produce the same Python versions. Regenerate that file only after building, auditing (`pip-audit`) and scanning (Trivy) the new closure. **Status: the multi-stage build was stopped before completing (slow PyPI), so its reproducibility and its scan results are NOT verified; see `dependency-audit.md`.** Treat any older image as carrying the unremediated OS-package findings recorded there.

## First deployment of this release (procedure; not executed against production)

1. Back up the database (`scripts/backup_postgres.sh`, see `backup-restore-runbook.md`; encrypt and move off-host per your policy).
2. Build and push images from the release commit.
3. Run the `api-migrate` step. The new revision `20261117_onboarding` only adds `organizations` and `invitations` (verified on a clean database, on a restored copy of an existing one, and on the live development database); it has a `downgrade()` that drops both tables.
4. Create the first platform admin from a trusted shell with database access: `DATABASE_URL=... python scripts/create_platform_admin.py admin@yourco.com "Name"` (password via `AEGISFORGE_ADMIN_PASSWORD` or prompt, minimum 12 characters).
5. As that admin, provision an organization (`POST /api/v1/organizations` or the Organization page). The owner invitation token is shown **once**; with `INVITATION_DELIVERY=smtp` it is emailed and not shown.
6. The owner accepts via the link, then manages members and invitations on the **Organization** page (navigation shows it only to roles the server says may manage members; the backend enforces every action).
7. Existing users: see below.

## Existing users

Users created before this release remain in `default-org` with their old roles. `default-org` has no row in `organizations`, so invitation and member-management endpoints return 404 for it. To move users into organizations use `scripts/migrate_users_to_orgs.py` with an explicit reviewed mapping file: **dry run by default** (writes only the optional report), `--execute --confirm-database <name>` to apply (one transaction, one audit event per change), `--rollback <report>` to undo. It never moves users who already belong to another organization, rejects duplicate mappings, requires `--allow-elevated` for owner/admin, and **does not move a user's historical requests or documents**: they stay in the old tenant and become invisible to the user (the dry run reports the counts). It has been tested on disposable SQLite databases only and has **not** been run against the live development database.

## Checkpoint retention

`scripts/checkpoint_cleanup.py` (dry run by default; `--execute` requires `--confirm-database`). Policy and validation are in `backup-restore-runbook.md`. Run the dry run first and review the counts; protected rows (active jobs, non-terminal requests) are never deleted.

## Cancellation semantics

Cancelling a request (`PATCH /requests/{id}/status` with `cancelled`) is atomic and final. A queued or claimed job for it does not execute; a running workflow stops at the next boundary (before each graph node, scheduler wave and task attempt), is recorded as cancelled, and is never retried or resumed. **An attempt already inside an agent or tool call is not interrupted**, so an external side effect already in flight can still complete; cancellation does not roll back external effects.

## Rollback

- Application: redeploy the previous image tag. The new tables are additive and ignored by the old code.
- Database: `alembic downgrade 20260904_phase42` drops `organizations` and `invitations` (any invitations are lost). Prefer rolling back the application only.
- Registration: setting `REGISTRATION_ENABLED=true` in production re-opens public registration into the shared organization; that is not recommended.

## NOT verified (do not assume)

TLS issuance and DNS (needs real host), reverse-proxy behaviour, resource limits, log retention, scheduled backups, worker autoscaling, zero-downtime migration, the production compose stack under load, the hardened multi-stage image build, real SMTP delivery, the frontend registration and Organization screens against a production-mode API (unit tests only).
