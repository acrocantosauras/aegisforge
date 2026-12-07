# Deployer checklist (items that need the target environment)

Tick each only after you have **evidence** (command output, screenshot, ticket); record it next to the item.

## Before first deploy
- [ ] Review and commit per `COMMIT_PLAN.md`; build the image from the release commit; run `scripts/verify_image.sh` and keep `test_output/<tag>/` with the release (closure = constraints, pip-audit clean, 0 fixable/CRITICAL in Trivy).
- [ ] Secrets set (never in git): `SECRET_KEY` (>= 32 chars), `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `CORS_ORIGINS`, `PUBLIC_APP_URL`; confirm `ENVIRONMENT=production`, `DEBUG=false`, `SAMPLE_KNOWLEDGE_ENABLED` unset.
- [ ] TLS and DNS: certificate issued by Caddy for the real host; HTTP redirects to HTTPS; `NEXT_PUBLIC_API_URL` is the public API host (the production build rejects loopback by design).
- [ ] Database: back up first; run `api-migrate` (head `20261205_tokver`); `POSTGRES_SHM_SIZE` and `maintenance_work_mem` sized per `backup-restore-runbook.md`.
- [ ] First platform admin created from a trusted shell (`scripts/create_platform_admin.py`); decide MFA/rotation/recovery procedure for that account.

## Email
- [ ] Set `INVITATION_DELIVERY=smtp`, `SMTP_*` (password from a secret store); send a real invitation through your relay with TLS + auth and accept it. (Verified so far only against a local sandbox without TLS/auth.)

## Alerts
- [ ] Choose receiver; write `deploy/alerting/secrets/webhook_url`; follow `alertmanager-prod-wiring.md`; confirm a firing **and** resolved test notification arrives. Define who is on call.
- [ ] Replace the placeholder `HighAPILatencyP95` threshold (2 s) with a measured SLO.

## Backups and DR
- [ ] Install the scheduler (`deploy/backup/` systemd units or CronJob) with an **encrypted** backup (`BACKUP_PASSPHRASE_FILE`); store the key separately from backups.
- [ ] Off-host copy to storage you control; verify retention and access control (backups contain every tenant's data).
- [ ] Alert on backup failure/staleness. Run the restore drill in the target environment; record real RTO/RPO. Decide on WAL archiving / PITR.

## Observability
- [ ] Point `OTEL_EXPORTER_OTLP_ENDPOINT` at a persistent trace backend (the bundled Jaeger is in-memory); run `scripts/trace_e2e_check.py` against it.
- [ ] Prometheus reachable by production API/workers; dashboards show data under real traffic.

## AI quality (needs an API key)
- [ ] Configure a real LLM and embedding provider; run `scripts/calibrate_retrieval.py`, set `RAG_MIN_VECTOR_SCORE`, re-run `scripts/retrieval_eval_v2.py`; run real workflows and review outputs and cost.

## Final acceptance
- [ ] Browser pass on the deployed production frontend: register is closed, invitation flow, role change, removal, sign-out.
- [ ] Load test on production-like hardware; connection and queue saturation behaviour.
- [ ] Independent security review / penetration test; rebuild and re-scan the image weekly (193 unfixed OS CVEs are an accepted risk until upstream fixes land).
