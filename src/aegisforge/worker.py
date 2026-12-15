"""Worker process for AegisForge async job execution.

Runs as a separate process, consuming jobs from Redis and executing workflows.
Supports graceful shutdown and health checks.

Phase 6B: Distributed-safe multi-worker execution with:
- Worker identity for tracking
- Heartbeat refresh during job execution
- Crash recovery scanning
- Graceful shutdown with claim cleanup
"""
from __future__ import annotations

import logging
import signal
import sys
import threading
import time
import uuid
from typing import Any

from aegisforge.async_execution.jobs import (
    InMemoryJobQueue,
    JobManager,
    JobWorker,
    RedisJobQueue,
)
from aegisforge.config import Settings, get_model_provider_from_settings, get_settings
from aegisforge.db.session import get_session_factory
from aegisforge.observability.metrics import set_active_claims, set_active_workers

logger = logging.getLogger(__name__)

# Graceful shutdown flag
_shutdown_requested = False


def _sanitize_redis_url(url: str) -> str:
    """Strip credentials from a Redis URL for safe logging.

    Redis URLs may embed credentials (redis://user:password@host:port/db).
    Logging the raw URL would leak the password into logs; this renders the
    credential portion as '***' while keeping the rest intact.
    """
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
        if parts.username is None and parts.password is None:
            return url
        netloc = parts.hostname or ""
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        if parts.username is not None:
            userinfo = "***"
            if parts.password is not None:
                userinfo = "***:***"
            netloc = f"{userinfo}@{netloc}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        return "<unparseable-redis-url>"


def _handle_signal(signum: int, frame: Any) -> None:
    global _shutdown_requested
    logger.info("Received signal %d, requesting shutdown...", signum)
    _shutdown_requested = True


def _create_job_handler(settings: Settings) -> Any:
    """Create the job handler that executes workflows."""
    from aegisforge.approval.service import ApprovalService
    from aegisforge.async_execution.jobs import JobCancelledError
    from aegisforge.domain.models import ExecutionJobStatus, RequestStatus
    from aegisforge.services.audit_service import record_audit_event
    from aegisforge.services.request_service import is_request_cancelled, update_request_status

    session_factory = get_session_factory(settings)
    from aegisforge.tools.side_effects import configure_default_ledger

    configure_default_ledger(session_factory)  # side-effecting tools are idempotent + duplicate-safe

    # F1: Create model provider from settings
    model_provider = get_model_provider_from_settings(settings)
    if model_provider is not None:
        logger.info("Worker LLM provider: %s", model_provider.provider_name)
    else:
        logger.info("Worker: No real LLM provider configured, using deterministic fallback")

    # F2: Create retrieval service
    retrieval_service = _create_retrieval_service(settings)

    # F9: Durable (DB-backed) checkpoint store shared with the API process
    from aegisforge.workflows.checkpoint import WorkflowCheckpointer, get_db_checkpoint_store

    checkpoint_store = get_db_checkpoint_store(settings)
    approval_service = ApprovalService(session_factory=session_factory, approval_timeout_hours=settings.approval_timeout_hours)

    def _update_job_model(db: Any, job: Any, status: str, result: dict[str, Any] | None = None, error: str | None = None) -> None:
        """Persist job lifecycle state to the database (source of truth)."""
        from aegisforge.db.models import ExecutionJobModel

        job_model = (
            db.query(ExecutionJobModel)
            .filter(
                ExecutionJobModel.id == job.job_id,
                ExecutionJobModel.organization_id == job.organization_id,
            )
            .first()
        )
        if job_model is None:
            return
        if job_model.status == ExecutionJobStatus.CANCELLED.value and status != ExecutionJobStatus.CANCELLED.value:
            return  # cancellation is terminal; a late writer must not resurrect the job
        job_model.status = status
        if result is not None:
            import json as _json

            job_model.result_json = _json.dumps(result)
        if error is not None:
            import json as _json

            job_model.error_json = _json.dumps([error])
        db.commit()

    def _cancel_job(db: Any, job: Any, request: Any, stage: str) -> None:
        """Record cancellation and stop: never executed further, never retried."""
        from aegisforge.tools.side_effects import SideEffectLedger, describe_side_effects

        try:
            effects = SideEffectLedger(session_factory).summary_for_request(job.request_id, job.organization_id or "")
        except Exception:
            effects = []
        effects_note = describe_side_effects(effects)
        _update_job_model(db, job, ExecutionJobStatus.CANCELLED.value, error=f"cancelled ({stage}). {effects_note}")
        record_audit_event(
            db,
            organization_id=job.organization_id or "",
            actor_id=getattr(request, "requested_by", None),
            action="workflow.cancelled",
            resource_type="request",
            resource_id=job.request_id,
            outcome="cancelled",
            metadata={"stage": stage, "workflow_id": job.workflow_id, "side_effects": effects,
                      "side_effects_note": effects_note},
            request_id=job.request_id,
        )
        raise JobCancelledError(stage)

    def _handle(job: Any) -> dict[str, Any]:
        """Execute a workflow for a job."""
        db = session_factory()
        try:
            from aegisforge.db.models import RequestModel

            organization_id = job.organization_id or ""
            if not organization_id:
                raise ValueError(f"Job {job.job_id} is missing an organization")
            request = (
                db.query(RequestModel)
                .filter(
                    RequestModel.id == job.request_id,
                    RequestModel.organization_id == organization_id,
                )
                .first()
            )
            if request is None:
                raise ValueError(
                    f"Request {job.request_id} not found for organization {organization_id}"
                )

            # Cancellation boundary 0: the job was claimed but the request was
            # cancelled (while queued, or between claim and start).  Nothing has
            # executed and no side effect has happened yet.
            if is_request_cancelled(db, job.request_id):
                _cancel_job(db, job, request, "before_execution")

            def _cancel_check() -> bool:
                check_db = session_factory()
                try:
                    return is_request_cancelled(check_db, job.request_id)
                finally:
                    check_db.close()

            # Persist job status: queued -> running
            _update_job_model(db, job, ExecutionJobStatus.RUNNING.value)

            # Record workflow start
            record_audit_event(
                db,
                organization_id=organization_id,
                actor_id=request.requested_by,
                action="workflow.started",
                resource_type="request",
                resource_id=job.request_id,
                outcome="success",
                request_id=job.request_id,
            )

            # Update status
            update_request_status(db, job.request_id, RequestStatus.EXECUTING)

            # F9: Create checkpointer for this workflow
            checkpointer = WorkflowCheckpointer(
                workflow_id=job.workflow_id,
                request_id=job.request_id,
                organization_id=organization_id,
                store=checkpoint_store,
            )

            # Execute the workflow with all dependencies.
            # Phase 6D: When a job is a retry (crash recovery or stuck-job
            # recovery), resume from the last durable checkpoint instead of
            # restarting the workflow from scratch.  This preserves all work
            # completed before the failure.
            from aegisforge.workflows.langgraph_workflow import execute_workflow

            is_retry_resume = job.retry_count > 0
            if is_retry_resume:
                logger.info(
                    "Job %s is retry #%d — resuming from checkpoint",
                    job.job_id, job.retry_count,
                )
                try:
                    from aegisforge.observability.metrics import record_workflow_checkpoint_resume
                    record_workflow_checkpoint_resume()
                except Exception:  # noqa: S110 — observability must never break execution
                    pass

            final_state = execute_workflow(
                request_id=job.request_id,
                intent=request.intent,
                user_id=request.requested_by,
                organization_id=organization_id,
                workflow_id=job.workflow_id,
                checkpointer=checkpointer,
                resume_from_checkpoint=is_retry_resume,
                model_provider=model_provider,
                retrieval_service=retrieval_service,
                approval_service=approval_service,
                job_id=job.job_id,
                trace_id=job.trace_id,
                cancel_check=_cancel_check,
            )

            final_status = final_state.get("status", "failed")

            # Cancellation observed at a workflow boundary: stop, persist nothing
            # as a result, and do not mark the request completed.
            if final_status == RequestStatus.CANCELLED.value:
                _cancel_job(db, job, request, "during_execution")

            # Persist results
            from aegisforge.services.execution_service import (
                _persist_agent_executions,
                _persist_tasks,
                _persist_tool_executions,
            )

            _persist_agent_executions(db, job.request_id, final_state)
            _persist_tool_executions(db, job.request_id, final_state)
            _persist_tasks(db, job.request_id, final_state)

            # If the workflow paused for approval, record that in the job
            if final_status == RequestStatus.ACTION_REQUIRES_APPROVAL.value:
                _update_job_model(
                    db,
                    job,
                    ExecutionJobStatus.WAITING_FOR_APPROVAL.value,
                    result={"workflow_id": job.workflow_id, "status": final_status},
                )
                record_audit_event(
                    db,
                    organization_id=organization_id,
                    actor_id=request.requested_by,
                    action="workflow.paused_for_approval",
                    resource_type="request",
                    resource_id=job.request_id,
                    outcome="success",
                    metadata={
                        "final_status": final_status,
                        "workflow_id": job.workflow_id,
                        "approval_id": final_state.get("approval_id", ""),
                    },
                    request_id=job.request_id,
                )
                return {
                    "request_id": job.request_id,
                    "workflow_id": job.workflow_id,
                    "status": final_status,
                    "approval_id": final_state.get("approval_id", ""),
                    "final_result": {},
                    "errors": [],
                }

            # Update final status
            try:
                status_enum = RequestStatus(final_status)
            except ValueError:
                status_enum = RequestStatus.COMPLETED

            update_request_status(db, job.request_id, status_enum)

            job_status = (
                ExecutionJobStatus.COMPLETED.value
                if status_enum == RequestStatus.COMPLETED
                else ExecutionJobStatus.FAILED.value
            )
            _update_job_model(db, job, job_status, result=final_state)

            # Record completion
            record_audit_event(
                db,
                organization_id=organization_id,
                actor_id=request.requested_by,
                action="workflow.completed",
                resource_type="request",
                resource_id=job.request_id,
                outcome="success" if status_enum == RequestStatus.COMPLETED else "failure",
                metadata={"final_status": final_status, "workflow_id": job.workflow_id},
                request_id=job.request_id,
            )

            return {
                "request_id": job.request_id,
                "workflow_id": job.workflow_id,
                "status": final_status,
                "final_result": final_state.get("final_result", {}),
                "errors": final_state.get("errors", []),
            }
        except JobCancelledError:
            raise  # cancellation is not a failure: no FAILED state, no retry
        except Exception as exc:
            # Ensure the request always reaches a terminal state.
            logger.exception("Worker handler exception for job %s", job.job_id)
            _org = job.organization_id or ""
            _actor = getattr(request, "requested_by", "") if "request" in locals() else ""
            try:
                update_request_status(
                    db, job.request_id, RequestStatus.FAILED
                )
                record_audit_event(
                    db,
                    organization_id=_org,
                    actor_id=_actor,
                    action="workflow.failed",
                    resource_type="request",
                    resource_id=job.request_id,
                    outcome="failure",
                    metadata={
                        "error": str(exc),
                        "workflow_id": job.workflow_id,
                    },
                    request_id=job.request_id,
                )
                _update_job_model(
                    db, job, ExecutionJobStatus.FAILED.value, error=str(exc)
                )
            except Exception:
                logger.exception(
                    "Failed to persist failure state for job %s", job.job_id
                )
            raise
        finally:
            db.close()

    def handler(job: Any) -> dict[str, Any]:
        """Run the job inside a span that joins the trace of the API request that queued it."""
        from aegisforge.observability.otel import (
            extract_context,
            set_attributes,
            set_error,
            start_span,
            use_context,
        )

        with use_context(extract_context(getattr(job, "trace_context", None))), start_span(
            "worker.job",
            {"aegis.job_id": job.job_id, "aegis.request_id": job.request_id, "aegis.workflow_id": job.workflow_id,
             "aegis.organization_id": job.organization_id or "", "queue.retry_count": job.retry_count},
        ) as span:
            try:
                result = _handle(job)
                set_attributes(span, {"workflow.status": str(result.get("status", ""))})
                return result
            except JobCancelledError:
                set_attributes(span, {"workflow.status": "cancelled"})
                raise
            except Exception as exc:
                set_error(span, exc)
                raise

    return handler


def _create_retrieval_service(settings: Settings) -> Any:
    """Create a RetrievalService if embedding provider is configured."""
    is_production = settings.environment not in ("development", "test", "")
    try:
        from aegisforge.rag.embeddings import get_embedding_provider
        from aegisforge.rag.relevance import policy_from_settings
        from aegisforge.rag.retrieval import RetrievalService
        from aegisforge.rag.vector_store import get_vector_store

        embedding_provider = get_embedding_provider(
            settings.embedding_provider,
            api_key=settings.embedding_api_key,
            base_url=settings.embedding_base_url,
            model=settings.embedding_model,
            dimension=settings.embedding_dimension,
            batch_size=settings.embedding_batch_size,
        )

        vector_store = get_vector_store(
            "pgvector" if settings.database_url.startswith("postgresql") else "memory",
            db_session_factory=lambda: get_session_factory(settings)(),
            dimension=settings.embedding_dimension,
        )

        retrieval_service: Any = RetrievalService(
            embedding_provider=embedding_provider,
            vector_store=vector_store,
            policy=policy_from_settings(settings),
        )
        if settings.rag_hybrid_enabled:
            from aegisforge.rag.hybrid import build_hybrid_retrieval_adapter

            retrieval_service = build_hybrid_retrieval_adapter(
                retrieval_service,
                vector_store,
                reranker_type=settings.rag_reranker,
                query_expansion_enabled=settings.rag_query_expansion_enabled,
                query_expansion_max=settings.rag_query_expansion_max,
                fusion_candidates=settings.rag_fusion_candidates,
                lexical_top_k=settings.rag_lexical_top_k,
                context_max_tokens=settings.rag_context_max_tokens,
            )
        return retrieval_service
    except Exception as exc:
        if is_production and settings.database_url.startswith("postgresql"):
            logger.critical(
                "PostgreSQL/pgvector retrieval service required in production "
                "but failed to initialize: %s. Failing clearly instead of "
                "silently falling back to in-memory vector store.",
                exc,
            )
            raise
        logger.warning("Could not create retrieval service: %s", exc)
        return None


def _build_stuck_job_config(settings: Settings) -> Any:
    """Map Settings to StuckJobConfig so env config is actually respected."""
    from aegisforge.async_execution.stuck_job_detector import StuckJobConfig

    return StuckJobConfig(
        enabled=settings.stuck_job_detection_enabled,
        max_job_age_seconds=settings.stuck_job_max_age_seconds,
        max_claim_age_seconds=settings.stuck_job_max_claim_age_seconds,
        max_execution_time_seconds=settings.stuck_job_max_execution_time_seconds,
        max_recoveries=settings.stuck_job_max_recoveries,
    )


def start_worker_metrics_server(settings: Settings) -> int | None:
    """Expose this worker process's Prometheus registry on an HTTP endpoint.

    Worker processes record event counters/histograms (worker_events_total,
    job_duration_seconds, queue_jobs_*, llm_requests_total, ... ) in their
    own prometheus_client registry. The API's /metrics surface cannot see
    them, so Prometheus scrapes each worker directly (compose: worker-1:9100,
    worker-2:9100 via the ``aegisforge-workers`` scrape job).

    Gauges that reflect global Redis state (active_workers, active_claims,
    queue_depth) are additionally refreshed by the API on its own /metrics
    scrape (refresh_worker_queue_gauges); both surfaces are consistent
    because they read the same authoritative Redis state.

    Returns the bound port, or None when the endpoint is disabled
    (worker_metrics_port == 0) or cannot start. Observability must never
    break execution: failures are logged, never raised.
    """
    port = max(0, settings.worker_metrics_port)
    if port == 0:
        logger.info("Worker metrics endpoint disabled (WORKER_METRICS_PORT=0)")
        return None
    try:
        from prometheus_client import start_http_server

        server, _thread = start_http_server(port, addr="0.0.0.0")
        bound_port = int(server.server_address[1])
        logger.info("Worker metrics endpoint listening on 0.0.0.0:%d", bound_port)
        return bound_port
    except Exception as exc:
        logger.warning(
            "Could not start worker metrics endpoint on port %d: %s", port, exc
        )
        return None


def run_worker(settings: Settings | None = None) -> None:
    """Main worker loop.

    Phase 6B: Multi-worker safe with heartbeat, recovery scanning, and
    worker registry.
    """
    settings = settings or get_settings()
    worker_id = f"worker-{uuid.uuid4().hex[:8]}"
    from aegisforge.observability.otel import init_tracing

    init_tracing(settings, "aegisforge-worker")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    # Register signal handlers
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("Starting AegisForge worker [%s]...", worker_id)
    # Phase 6G: never log raw Redis URLs — they may embed credentials.
    logger.info("Redis URL: %s", _sanitize_redis_url(settings.redis_url))

    # P2 hardening: expose this worker's Prometheus registry so the
    # aegisforge-workers scrape job sees worker-process counters.
    start_worker_metrics_server(settings)

    # F7: Create queue — fail clearly if Redis is unavailable in production
    is_production = settings.environment not in ("development", "test", "")
    from aegisforge.async_execution.jobs import JobQueue as _JobQueue

    queue: _JobQueue
    try:
        import redis

        redis_client = redis.from_url(settings.redis_url, decode_responses=True)
        redis_client.ping()
        queue = RedisJobQueue(redis_client)
        logger.info(
            "Connected to Redis at %s", _sanitize_redis_url(settings.redis_url)
        )
    except Exception as exc:
        if is_production:
            logger.critical(
                "Redis is required in production but unavailable: %s. "
                "Worker cannot start without durable queue. Exiting.",
                exc,
            )
            sys.exit(1)
        else:
            logger.warning(
                "Redis not available (%s) in %s environment, using in-memory queue. "
                "Jobs will NOT survive worker restart.",
                exc,
                settings.environment,
            )
            queue = InMemoryJobQueue()

    # Create job manager and worker
    job_manager = JobManager(queue)
    handler = _create_job_handler(settings)
    # Phase 6G: advertise capacity so claim-time admission reflects what this
    # worker loop can actually run (one job at a time per loop).
    job_worker = JobWorker(
        job_manager, handler, worker_id=worker_id, capacity=max(1, settings.worker_capacity)
    )

    # Phase 6B: Register worker in Redis registry
    job_worker.register_in_registry()
    logger.info("Worker [%s] registered in worker registry", worker_id)

    # Phase 6B: Start heartbeat thread
    def _heartbeat_loop() -> None:
        from aegisforge.observability.metrics import set_worker_capacity

        while not _shutdown_requested:
            try:
                # Refresh job heartbeat if processing
                job_worker.send_heartbeat()
                # Refresh worker registry heartbeat (also re-advertises capacity)
                job_worker.refresh_registry()
                # Update active workers metric
                if isinstance(queue, RedisJobQueue):
                    active = queue.get_active_workers()
                    set_active_workers(len(active))
                    # Phase 6G boundedness: sweep dead worker registrations
                    # (crashed workers must not accumulate in the registry,
                    # capacity, or active-job hashes forever).
                    try:
                        queue.cleanup_dead_worker_state()
                    except Exception:  # noqa: S110 — cleanup is best-effort
                        pass
                    # Update active claims metric
                    try:
                        import time as _time

                        now = _time.time()
                        active_claims = queue._redis.zrangebyscore(
                            "aegisforge:active_claims", str(now), "+inf"
                        )
                        set_active_claims(len(active_claims))
                    except Exception:  # noqa: S110
                        pass
                    # Phase 6G: capacity utilization gauges (bounded)
                    try:
                        active_jobs = queue.get_worker_active_jobs(worker_id)
                        set_worker_capacity(
                            max(1, settings.worker_capacity), active_jobs
                        )
                    except Exception:  # noqa: S110
                        pass
            except Exception:  # noqa: S110 — observability must never break execution
                pass
            time.sleep(max(1, settings.worker_heartbeat_interval_seconds))

    heartbeat_thread = threading.Thread(
        target=_heartbeat_loop, daemon=True, name=f"heartbeat-{worker_id}"
    )
    heartbeat_thread.start()

    # Phase 6B: Start recovery scan thread
    # Phase 6C: Also run stuck-job detection (wired from Settings so that
    # STUCK_JOB_* environment variables are actually respected)
    def _recovery_loop() -> None:
        stuck_detector = None
        if isinstance(queue, RedisJobQueue):
            from aegisforge.async_execution.stuck_job_detector import StuckJobDetector

            stuck_detector = StuckJobDetector(
                redis_client=queue._redis,
                config=_build_stuck_job_config(settings),
            )

        while not _shutdown_requested:
            try:
                time.sleep(max(1, settings.worker_recovery_scan_interval_seconds))
                if _shutdown_requested:
                    break
                recovered = job_worker.recover_expired_jobs()
                if recovered:
                    logger.info(
                        "Worker [%s] recovered %d expired job(s): %s",
                        worker_id, len(recovered), recovered,
                    )

                # Phase 6C: Stuck job detection
                if stuck_detector is not None:
                    from aegisforge.observability.metrics import (
                        record_stuck_job_detected,
                        record_stuck_job_recovered,
                    )

                    stuck_jobs = stuck_detector.scan_for_stuck_jobs()
                    for stuck_info in stuck_jobs:
                        record_stuck_job_detected()
                        logger.warning(
                            "Stuck job detected [%s]: %s",
                            stuck_info.job_id,
                            stuck_info.reason,
                        )
                        if stuck_detector.recover_stuck_job(stuck_info):
                            record_stuck_job_recovered()
                            logger.info(
                                "Worker [%s] recovered stuck job %s",
                                worker_id,
                                stuck_info.job_id,
                            )
            except Exception:  # noqa: S110 — observability must never break execution
                pass

    recovery_thread = threading.Thread(
        target=_recovery_loop, daemon=True, name=f"recovery-{worker_id}"
    )
    recovery_thread.start()

    logger.info("Worker [%s] ready, polling for jobs...", worker_id)

    poll_interval = 1.0
    while not _shutdown_requested:
        try:
            job = job_worker.process_next_job()
            if job is not None:
                logger.info(
                    "Worker [%s] processed job %s: %s",
                    worker_id, job.job_id, job.status.value,
                )
                poll_interval = 1.0
            else:
                time.sleep(poll_interval)
                poll_interval = min(poll_interval * 1.5, 10.0)
        except Exception:
            logger.exception("Worker error")
            time.sleep(5.0)

    # Phase 6B: Graceful shutdown — unregister from registry
    job_worker.unregister_from_registry()
    logger.info("Worker [%s] shutdown complete", worker_id)


if __name__ == "__main__":
    run_worker()
