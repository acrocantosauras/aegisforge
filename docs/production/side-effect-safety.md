# Side-Effect Safety: Cancellation, Retries and Duplicate Execution (2026-12-05)

Status vocabulary: VERIFIED / PARTIALLY VERIFIED / NOT TESTED.

## The problem

Workflow execution is **at-least-once**: a task retry, a worker crash followed by resume, a redelivered job or an approval-resume re-runs the agent and therefore its tool calls. For read-only tools that is harmless. For a tool with an external side effect (send, create, update, delete, pay) it can repeat the effect. Separately, cancellation is cooperative: it is observed at boundaries, so a tool call already in flight is not interrupted.

## What is guaranteed now

| Guarantee | Mechanism | Evidence |
|---|---|---|
| A cancelled request never starts new work | Checks at job start, before every graph node, scheduler wave and task attempt; atomic cancel also cancels job rows; cancelled jobs are terminal, not failed, never retried or resumed | 21 unit tests + 2 real Redis/PostgreSQL race tests (VERIFIED) |
| A side-effecting call runs **at most once per (organization, request, workflow, task, tool, arguments)** across retries, resumes, redelivery and restarts | Durable ledger (`side_effect_ledger`, unique `idempotency_key`) claimed before the call; a recorded success is **replayed** instead of re-executed | 12 unit tests + real-PostgreSQL test: 8 concurrent duplicate deliveries, 1 execution, 3 repeated runs (VERIFIED) |
| An ambiguous outcome is never blindly repeated | Timeouts and calls interrupted by a crash leave the entry `unknown`/`started`; the next attempt is refused with `side_effect_uncertain` and the task fails visibly | unit tests (VERIFIED) |
| A clean tool failure can be retried | Tool-reported errors mark the entry `failed`; a retry atomically re-claims it (attempts counted) | unit tests (VERIFIED) |
| No side effect without protection | If the ledger is unavailable, or the call lacks organization/request context, the side-effecting tool is **not attempted** (fail closed) | unit tests (VERIFIED) |
| Honest reporting on cancellation | The cancellation audit event and the job error list every side-effecting operation and its state ("completed", "started and its outcome is UNKNOWN", "failed before taking effect") and state explicitly that nothing was rolled back | unit test (VERIFIED) |
| Tenant scoping and data minimization | Keys include the organization; summaries are org-filtered; tool **inputs are stored only as a hash** (the tool's output is stored, tenant-scoped, to allow replay) | unit + PostgreSQL tests (VERIFIED) |

Which tools are covered: any tool whose definition has `read_only=False` or `external_side_effect=True`. MCP tools inherit these flags from server configuration (`read_only_default`, and `external_side_effect` for high/critical risk). Read-only tools such as `knowledge.search` are unaffected.

## What is NOT guaranteed (do not claim otherwise)

- **No exactly-once.** If a worker crashes after the external system applied an effect but before the outcome was recorded, the entry stays `started`; the system refuses to repeat it and reports the outcome as **unknown**. Someone must check the external system and resolve the entry (`SideEffectLedger.resolve(key, "succeeded"|"failed")`). There is no admin UI or API for this yet.
- **No interruption of in-flight calls.** No current tool supports cancellation; a call that has started runs to completion or timeout. Cancellation takes effect at the next boundary, and the report says which operations had already started.
- **No undo.** Cancellation and failure never roll back external effects.
- **Downstream idempotency is opt-in.** The key is exposed to the tool (`context.metadata["idempotency_key"]`) so a tool can pass it to an API that supports idempotency keys; no current tool does.
- A tool that reports an error *after* partially applying an effect would be treated as a clean failure and could be retried. Tools with that behaviour must raise a timeout-style error (or be fixed) instead.

## Operations

- New table from migration `20261121_ledger` (additive; verified up, down and up again on PostgreSQL).
- Watch for `side_effect_uncertain` in task errors and `workflow.cancelled` audit events with non-empty `side_effects`; each needs a human decision.
- Ledger rows accumulate; add them to the retention policy (not implemented yet; low volume, one row per side-effecting call).
