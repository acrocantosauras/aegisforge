# Commit plan (historical: executed and merged)

This plan was carried out and squash-merged into `main` as `4789fe2` (PR #1). It is kept for traceability; do not run it again.

Rules: stage by **explicit path only** (never `git add .` / `-A`), one commit at a time, run the checks listed before each, work on a new branch (`git switch -c release/secure-rc`), review `git diff --cached --stat` before every commit.

## Constraint you should know about

Several files contain hunks from more than one feature (`config.py`, `app.py`, `db/models.py`, `domain/models.py`, `worker.py`, `request_service.py`, `execution_service.py`, `tools/registry.py`, `observability/tracing.py`). Splitting hunks needs interactive `git add -p`, which this environment cannot do. So each shared file goes into the **first commit that needs it**; later commits stay consistent, but commits 1 to 3 are not independently revertible from the shared settings/models. If you want hunk-pure commits, run `git add -p` yourself for those files.

## Commits, in order

**1. `feat(auth): tenant-scoped onboarding, roles and token revocation`**
- Backend: `src/aegisforge/auth/{roles,security}.py`, `services/{auth_service,onboarding_service,invitation_delivery,user_org_migration}.py`, `api/routes/{auth,organizations,audit,approvals,documents,evaluation,requests}.py`, shared: `config.py`, `db/models.py`, `domain/models.py`, `app.py`, `db/session.py`
- Migrations: `alembic/versions/20261117_org_onboarding.py`, `20261121_side_effect_ledger.py`, `20261205_token_version.py` (the ledger table lives in `db/models.py`, so its migration ships here)
- Frontend: `frontend/src/app/{accept-invitation,organization}/`, `src/lib/{onboarding.ts,auth.tsx}`, `src/components/shell/{AppShell.tsx,AppShell.test.tsx}`, `src/app/register/page{,.test}.tsx`, `frontend/next.config.js`
- Scripts: `scripts/{create_platform_admin.py,migrate_users_to_orgs.py}`
- Tests: `tests/test_{jwt_backend,token_revocation,org_onboarding,org_delivery_and_me,user_org_migration,registration_policy,phase_authz_hardening,evaluation_metrics_tenancy}.py`, `tests/integration/test_invitation_concurrency.py`
- Also: `pyproject.toml` (PyJWT) goes in commit 6 with the rest of the dependency changes.
- Check: `ruff`, `mypy src`, those tests, `vitest`, `tsc`, `next lint`.

**2. `feat(workflows): queued cancellation, checkpoint retention`**
`src/aegisforge/{worker.py,async_execution/jobs.py,workflows/{langgraph_workflow,scheduler,checkpoint_retention}.py,services/{request_service,execution_service}.py}`, `scripts/checkpoint_cleanup.py`, `tests/{test_queued_cancellation,test_checkpoint_retention}.py`, `tests/integration/test_cancellation_redis.py`, `tests/{test_phase5_e2e,test_tools}.py` (modified)

**3. `feat(tools): idempotent side-effect ledger`**
`src/aegisforge/tools/{side_effects,registry}.py`, `agents/base.py`, `tests/test_side_effect_ledger.py`, `tests/integration/test_side_effect_concurrency.py`, `docs/production/side-effect-safety.md`

**4. `fix(rag): typed retrieval errors, answerability gate, honest provenance`**
`src/aegisforge/rag/{errors,relevance,hybrid,retrieval,vector_store}.py`, `agents/{rag_agent,research_agent}.py`, `tools/knowledge_tool.py`, `demo/seed.py`, `scripts/{calibrate_retrieval,retrieval_eval_v2,retrieval_quality_report}.py`, `tests/eval/`, `tests/test_{knowledge_retrieval_errors,sample_knowledge_policy,relevance_policy,retrieval_eval_v2}.py`, `tests/integration/test_vector_search_errors.py`

**5. `feat(observability): OpenTelemetry tracing, Jaeger, alert rules, Alertmanager template`**
`src/aegisforge/observability/{otel,tracing,metrics}.py`, `tests/test_tracing_otel.py`, `scripts/trace_e2e_check.py`, `observability/{alert-rules.yml,otel-collector-config.yaml,alertmanager.yml.example}`

**6. `build: pinned multi-stage image, SBOM/scan verification, compose hardening`**
`Dockerfile`, `constraints-runtime.txt`, `pyproject.toml`, `docker-compose.yml`, `docker-compose.prod.yml`, `scripts/verify_image.sh`, `.gitignore`

**7. `ops: backup, restore and DR tooling`**
`deploy/backup/`, `scripts/{backup_postgres,backup_restore_verify,backup_restore_drill,restore_app_check,dr_measure}.sh|py`, `scripts/{load_test_v2.py}`

**7b. `ops(alerting): optional Alertmanager overlay`**
`deploy/alerting/{alertmanager.yml,docker-compose.alerting.yml}`, `.gitignore` (secrets entry; commit with 6)

**8. `docs: production readiness assessment and runbooks`**
`docs/production/` (incl. this file, `DEPLOYER_CHECKLIST.md`, `alertmanager-prod-wiring.md`)

## Do NOT commit (decide with the owner)

- **Your own modifications:** `frontend/src/lib/api.ts`, `frontend/.qa/cdp.mjs`, `frontend/.qa/flagship.mjs`.
- **Scratch and probes (untracked):** `auth_probe_*/`, `boot_stress_*/`, `debug_import*/`, `prod_probe/`, `tmp_pilot/`, `test_output/`, root `*.py` helpers (`cl.py`, `check_listen.py`, `fdinspect_worker.py`, `inspect_worker_fds.py`, `nettcp_parse.py`), `*.patch`, `.gitconfig.local`, `.claude/`, and the old `scripts/` helpers (`block_check2`, `block_leak_check`, `final_progress_check`, `final_t4_block_check`, `needle_check_final`, `session4_t4_check`, `t4_section_check`, `validate_verification_progress`, `repair_verification_progress`, `rewrite_t4`, `tmp_live_metrics_check`, `tmp_multi_job_check`, `load_test.py`).
- **Pre-existing untracked docs I did not write (need your call):** `docs/{backup-restore,load-testing,operations-runbook,vector-integrity-report,verification-progress}.md`, `production-readiness-report-previous.md`, `requirements-lockfile.txt`.
- `audit.py` currently shows a whole-file diff (stray CR in HEAD); it is in commit 1. To keep that noise out, commit a line-ending normalization of HEAD's `audit.py` on its own first.
