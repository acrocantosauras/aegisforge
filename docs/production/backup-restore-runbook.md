# Backup and Restore Runbook

## DR measurements at scale (2026-12-05) and scheduling

Synthetic dataset on a disposable PostgreSQL 16 + pgvector container: 100,000 vectors (HNSW index) + 100,000 checkpoints, database 495 MB, dump 178 MB. Script `scripts/dr_measure.sh`; raw: `test_output/overnight4/dr_100k_default/`, `dr_100k_tuned/result.json`.

| Setting | pg_dump | Restore incl. HNSW rebuild | Parallel restore (-j4) | Vectors identical |
|---|---:|---:|---:|---|
| Server defaults (64 MB /dev/shm) | 81.4 s | 564.7 s | invalid run (discarded) | yes |
| `maintenance_work_mem=512MB`, `shm_size` 1 GB | 46.8 s | **274.2 s** | 308.3 s | yes / yes |

- **The HNSW index rebuild dominates restore time**; parallel restore does not help (one index). Set `maintenance_work_mem` for the restore session and give PostgreSQL enough shared memory (`POSTGRES_SHM_SIZE`, default `1gb` in compose), otherwise index builds fail with "No space left on device".
- **RTO planning input:** about 5 minutes per 100k vectors on this laptop-class host plus transfer and verification time. Measure again on target hardware.
- **RPO:** equals the backup interval for logical dumps. PITR (WAL archiving) is NOT configured.
- **Scheduling templates (not installed anywhere):** `deploy/backup/` contains a systemd service + timer for `backup_postgres.sh`, a restore-drill timer, and a Kubernetes CronJob. They never upload; off-host copy, key storage/rotation and failure alerting remain deployment decisions (G-23).

_Sections below are earlier history, kept for traceability._

Status key: VERIFIED / PARTIALLY VERIFIED / NOT TESTED. Everything marked VERIFIED was executed on 2026-11-17 with `scripts/backup_restore_verify.sh` and `scripts/restore_app_check.py`; raw output is in `test_output/restore_drill/` and the session logs.

## What is backed up

One PostgreSQL 16 + pgvector database (`aegisforge`). Redis holds queue/lease/worker state only; it is **not** part of the backup and is rebuilt from PostgreSQL job state (recovery of in-flight jobs relies on lease expiry, see the reliability section of the report). Uploaded document bytes are stored as extracted text/chunks in PostgreSQL; there is no separate file store.

## Procedure (VERIFIED)

1. **Backup** (read-only on the source):
   `docker exec <pg-container> pg_dump -U <user> -Fc <db> > backup.dump`
2. **Integrity**: `pg_restore --list < backup.dump | wc -l` must parse (107 table-of-contents entries in the drill). Record `sha256sum backup.dump`.
3. **Restore into a FRESH database** (never over an existing one):
   `createdb restore_drill_<stamp>`; `CREATE EXTENSION vector`; `pg_restore --no-owner --no-privileges --exit-on-error -d restore_drill_<stamp> < backup.dump`
4. **Verify** (script does all of this): migration revision equal, extensions equal, column/index/constraint counts and a column-definition checksum equal, per-table row counts equal, per-table id checksums equal, orphan scan, pgvector vectors byte-identical (md5 over `embedding::text`), HNSW index present, identical top-5 similarity ranking.
5. **Application-level check**: `python scripts/restore_app_check.py <restored-db-url>`: ORM reads, register + login + create request + read-after-write through the real API, tenant/owner-scoped vector retrieval through `PgVectorStore`, and cross-tenant / wrong-owner retrieval returning nothing.
6. **Migrate forward from an older backup**: `DATABASE_URL=<restored-db-url> alembic upgrade head` (drill: `20260904_phase42` to `20261117_onboarding`, all 406 users preserved).

## Measured results (drill of 2026-11-17)

Source: the local development database, 406 users, 400 requests, 370 documents, 1,890 chunks, 1,505 vectors, 32,548 workflow checkpoints, about 3.5 MB dump.

| Measure | Result |
|---|---|
| Backup duration | 1 s |
| Restore duration | 3 s (plus verification) |
| Row counts, 17 tables | all equal |
| Key-table id checksums (6 tables) | all equal |
| Vector md5 / top-5 ranking | equal |
| Schema fingerprints | equal |
| Revision / extensions | `20260904_phase42` / `plpgsql, vector` on both |
| Orphans (chunks, tasks, approvals, requests) | 0 |
| App checks (9) | 9 PASS |

## Backup automation (scripts/backup_postgres.sh, 2026-11-21)

Local-only; **never uploads anything**. Default is a dry run that writes nothing.

`PG_CONTAINER=... PG_USER=... PG_DB=... bash scripts/backup_postgres.sh` (dry run), add `EXECUTE=1 [BACKUP_DIR=] [KEEP=7] [BACKUP_PASSPHRASE_FILE=<file>]` to create a backup. It runs a read-only `pg_dump -Fc`, verifies the archive parses (`pg_restore --list`), records sha256, optionally encrypts with AES-256-CBC + PBKDF2 using a passphrase **file** (never an argument or environment value), proves the ciphertext decrypts to the original bytes before deleting the plaintext, writes a manifest, and prunes to the newest `KEEP` backups.

Verified on a disposable scratch PostgreSQL 16 database (not the live one):
- Dry run wrote nothing; three executions with `KEEP=2` left exactly the two newest backups and manifests.
- Encrypted backup: the file begins with `Salted__`, no plaintext dump remained, the manifest recorded both hashes, the decrypted file restored cleanly (`pg_restore --exit-on-error`, 19 public tables), and decryption with a wrong key failed.
- Defects found and fixed during testing: (1) Windows `openssl` could not read an MSYS-style passphrase path; (2) a mid-run failure left the **plaintext dump behind**. A cleanup trap now removes partial and plaintext files on any failure (verified with a dump of a nonexistent database: nothing left behind). Empty passphrase file, bad `KEEP` and unreachable database are rejected up front.

**Not provided and not tested** (deployment decisions): scheduling (cron/systemd/CronJob), off-host or off-site copy, encryption-key storage and rotation, automated restore tests, backup-failure alerting, point-in-time recovery (WAL archiving), retention beyond a count. Unencrypted backups must not leave the host. Backups made with this script contain all tenants' data; handle them as the most sensitive artifact in the system.

## Checkpoint lifecycle (investigation and tool; live data NOT modified)

Read-only inspection of the live development database (2026-11-21; raw: `test_output/overnight3/checkpoint_findings_live_readonly.txt`): 33,854 `workflow_checkpoints` rows across 570 workflow ids. 336 ids have a `workflows` row (and a job); **234 ids (30,328 rows) have neither a workflow row nor a job.** All 234 carry test-fixture id prefixes: `wf-6e-mono` (77 ids, 15,400 rows), `wf-6e-last` (73 ids, 14,600 rows), `wf-pg-e2e` (40), `wf-pg-cp` (40), `wf-6e-crash` (4); they date from 2026-09-04 to 2026-11-15. Real workflows hold a median of 13 rows (max 17); the fixture ids hold up to 200 each. Likely cause: earlier test runs executed against the live development database before the disposable-infrastructure guard existed, and nothing ever deleted checkpoint rows. 40 of these fixture ids still have a request in `action_requires_approval`, so they must be treated as **protected** by any automated policy even though they are test debris.

There is no foreign key from checkpoints to workflows (a soft reference), so deleting a workflow does not remove its checkpoints. No workflow-deletion API exists.

`scripts/checkpoint_cleanup.py` (policy in `src/aegisforge/workflows/checkpoint_retention.py`) is dry-run by default; `--execute` additionally requires `--confirm-database <name>`. Rows are **protected** (never deleted) when the workflow has a job in queued/running/retrying/waiting_for_approval or the checkpoint's request is not terminal; otherwise they are deletable when orphaned (no workflow or job) and older than 7 days, or when terminal and older than 30 days. The predicate is re-evaluated inside every bounded DELETE batch (500 rows), and the run is idempotent.

Validated on a disposable restored copy of the live data: 32,548 rows before, 844 after (31,704 deleted in 64 batches); the checksum of the protected set was identical before and after; a second run deleted 0; the live database was unchanged. Unit tests (7) cover protection, grace periods, batching, idempotence, dry run and a workflow that becomes active between planning and deletion.

## Limitations (do not read these as guarantees)

- RPO/RTO are **not** established. The drill proves a logical dump restores correctly at about 3.5 MB; restore time at production size is NOT TESTED. Logical `pg_dump` gives an RPO equal to the backup interval; point-in-time recovery needs WAL archiving, which is NOT configured or tested.
- `scripts/backup_postgres.sh` can encrypt locally, but nothing schedules it, ships backups off-host, manages keys, or alerts on failure. Until scheduling, encryption, off-host storage and restore verification have **all** been put in place and tested in the target environment, production backups must not be described as operational.
- Restore of Redis state is not applicable; Redis is treated as rebuildable.
- Deleted documents: vector and chunk deletion paths are tested by the unit/integration suites; backups taken before a deletion still contain that data (retention policy decision).
- The drill ran on a scratch container on the same Docker host as the source; a cross-host restore was not tested.
