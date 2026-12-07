"""Evaluation and metrics API endpoints for AegisForge.

Provides: evaluation results, system metrics, execution metrics.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from aegisforge.auth.roles import is_org_privileged
from aegisforge.db.models import UserModel
from aegisforge.db.session import get_db
from aegisforge.observability.tracing import get_metrics_collector
from aegisforge.services.auth_service import get_current_user

router = APIRouter(prefix="/evaluation", tags=["evaluation"])


class MetricsSummary(BaseModel):
    count: int = 0
    avg_workflow_duration_ms: int = 0
    avg_planner_latency_ms: int = 0
    avg_retrieval_latency_ms: int = 0
    total_tool_calls: int = 0
    total_retries: int = 0
    total_failures: int = 0
    success_rate: float = 0.0


class ExecutionMetricsRead(BaseModel):
    request_id: str
    workflow_id: str = ""
    planner_latency_ms: int = 0
    retrieval_latency_ms: int = 0
    model_latency_ms: int = 0
    tool_latency_ms: int = 0
    workflow_duration_ms: int = 0
    queue_latency_ms: int = 0
    retrieval_count: int = 0
    tool_call_count: int = 0
    retry_count: int = 0
    failure_count: int = 0
    approval_wait_count: int = 0
    final_status: str = ""
    planner_type: str = ""
    model_name: str = ""
    tokens_used: int = 0


@router.get("/metrics", response_model=MetricsSummary)
def get_metrics_summary(
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> MetricsSummary:
    """Get aggregate evaluation metrics for the caller's authorized requests.

    SECURITY: the in-process collector holds every tenant's records, so the
    aggregation is restricted to request ids the caller owns (org + owner;
    admin/manager see their whole organization).  Never aggregate unscoped.
    """
    from aegisforge.db.models import RequestModel

    query = db.query(RequestModel.id).filter(
        RequestModel.organization_id == user.organization_id
    )
    if not is_org_privileged(user.role):
        query = query.filter(RequestModel.requested_by == user.id)
    allowed = {row[0] for row in query.all()}
    collector = get_metrics_collector()
    summary = collector.get_summary(allowed)
    return MetricsSummary(**summary)


@router.get("/metrics/{request_id}", response_model=ExecutionMetricsRead | None)
def get_execution_metrics(
    request_id: str,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user),
) -> ExecutionMetricsRead | None:
    """Get execution metrics for a specific request.

    SECURITY: metrics are keyed by request id and may reveal that a request
    exists plus its execution fingerprint.  Unknown id, foreign request, and
    unauthorized request all return ``null`` — indistinguishable, so the
    endpoint is not an existence oracle.
    """
    from aegisforge.db.models import RequestModel

    request = db.query(RequestModel).filter(RequestModel.id == request_id).first()
    if (
        request is None
        or request.organization_id != user.organization_id
        or request.requested_by != user.id
    ):
        return None

    collector = get_metrics_collector()
    metrics = collector.get(request_id)
    if metrics is None:
        return None
    return ExecutionMetricsRead(**metrics.to_dict())
