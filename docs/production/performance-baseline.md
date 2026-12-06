# Performance Baseline (local, small, deterministic providers)

**This is a smoke-level local baseline, not a capacity statement.** No production capacity, SLO or scaling recommendation can be derived from it. **All workflow numbers use deterministic LLM/embedding providers: they say nothing about real-LLM latency, token use or cost.**

## Method (scripts/load_test_v2.py, 2026-11-21)

- Environment: Windows 11 host with about 6 GB RAM, Docker Desktop VM (2.77 GiB), compose stack with 1 API process, 2 workers, PostgreSQL 16 + pgvector, Redis 7. The stack under test was the **earlier-built images** (before this mission's later code changes); other work was running on the host (not an isolated benchmark box).
- Users are registered and logged in **before** timing starts (bcrypt cost reported separately: register+login p50 0.44 s, p95 0.45 s over 44 users).
- Warm-up: 2 unmeasured workflows. Then for each concurrency level (2, 4, 8) **3 repeats**, each with fresh users. Per workflow: POST request, POST execute-async, poll status every 0.5 s to a terminal state (deadline 120 s).
- Measured per run: submit latency, end-to-end latency (p50/p95/p99), read-path latency (status GET and list), throughput, error rate, a queue-wait proxy (end-to-end minus the fastest end-to-end in the run), and peak CPU/memory per container from `docker stats` once per second.
- Across repeats: mean, standard deviation and coefficient of variation (CV).
- Bounded: concurrency cap 32 (max used 8), per-workflow deadline, health check before every run.

## Results (VERIFIED, as measured; raw: `test_output/overnight3/load_v2.json`)

| Concurrency | Workflows (timed) | Errors | E2E p95, mean of 3 runs (CV) | Throughput, mean (CV) | Read-path p95 | Submit p95 |
|---:|---:|---:|---|---|---|---|
| 2 | 6 | 0 | 1.63 s (3.9%) | 0.90 wf/s (4.3%) | 0.016 s | 0.047 s |
| 4 | 12 | 0 | 1.65 s (2.4%) | 1.75 wf/s (2.7%) | 0.016 s | 0.062 s |
| 8 | 24 | 0 | 1.79 s (3.9%) | 3.10 wf/s (5.9%) | 0.047 s | 0.266 s |

42 timed workflows (plus 2 warm-up), 0 failures. Peak container samples at concurrency 8: API about 66% CPU / 151 MiB, each worker about 32% CPU / 133 MiB, PostgreSQL about 26% CPU / 95 MiB, Redis about 1% CPU / 17 MiB.

Reading the numbers without overstating them:
- End-to-end time stays about 1.6 to 1.8 s while throughput scales with concurrency (0.9 to 3.1 wf/s). A near-constant floor suggests latency here is dominated by polling intervals (client poll 0.5 s, worker idle poll backoff) rather than computation. This was **not profiled**; it is an inference.
- At concurrency 8 the queue-wait proxy p95 rises to 0.58 s and submit p95 to 0.27 s, the first visible sign of contention. The knee of the curve was **not found** because the test stopped at 8 (a prior single-run test reached 16 without failures).
- Variability across repeats is low (CV below 6%) at these levels. The earlier single-run baseline (4 to 6 s end to end) was slower because it also ran during other host activity and included registration; the two should not be compared directly.

## Not measured (NOT TESTED)

PostgreSQL connection counts and pool saturation, Redis behaviour under load, RAG retrieval throughput under load, queue saturation and backpressure (no level high enough to saturate 2 workers), long-running workflows (all workflows are about 1.6 s), cancellation under load, database degradation and recovery after overload, memory growth over time, concurrency above 16, any real-LLM latency/tokens/cost. There is therefore **no capacity recommendation and no SLO**; the 2 s p95 alert threshold remains a placeholder.

## Observations that need follow-up

- The in-process metrics collector is bounded (10,000 records) but process-local.
- `workflow_checkpoints` grew to 33,854 rows in the dev database; the retention tool (see `backup-restore-runbook.md`) is validated on a disposable copy only.
