from __future__ import annotations

import logging
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# Placeholder secret keys that must never reach a production process.
_INSECURE_SECRET_KEYS = frozenset(
    {
        "",
        "dev-secret-key-change-me",
        "change-me-in-production",
        "change-me",
        "changeme",
        "secret",
        "test-secret",
    }
)

_PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod"})

# Minimum secret length for production (OWASP credential guidance).
_MIN_PRODUCTION_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = Field(default="aegisforge")
    environment: str = Field(default="development")
    debug: bool = Field(default=False)
    api_prefix: str = Field(default="/api/v1")
    database_url: str = Field(default="sqlite:///./aegisforge.db")
    redis_url: str = Field(default="redis://localhost:6379/0")
    secret_key: str = Field(default="dev-secret-key-change-me")
    access_token_expire_minutes: int = Field(default=60)

    # LLM Provider Settings
    llm_provider: str = Field(default="openai")
    llm_model: str = Field(default="gpt-4o-mini")
    llm_api_key: str = Field(default="")
    # Base URL of the OpenAI-compatible API (used when llm_provider="openai").
    llm_base_url: str = Field(default="https://api.openai.com/v1")
    llm_temperature: float = Field(default=0.0)
    llm_max_tokens: int = Field(default=4096)
    # Let the configured model write the final answer from the retrieved passages.
    # The passage text is sent to the model provider; turn off to keep it local.
    synthesis_llm_enabled: bool = Field(default=True)
    llm_timeout_seconds: int = Field(default=60)
    llm_max_retries: int = Field(default=3)

    # Embedding Settings
    embedding_provider: str = Field(default="deterministic")
    embedding_model: str = Field(default="text-embedding-3-small")
    embedding_api_key: str = Field(default="")
    embedding_base_url: str = Field(default="https://api.openai.com/v1")
    embedding_dimension: int = Field(default=384)
    embedding_batch_size: int = Field(default=32)

    # Document Ingestion Settings
    max_document_size_bytes: int = Field(default=10_485_760)  # 10MB
    allowed_content_types: str = Field(default="text/plain,text/markdown,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    chunk_size: int = Field(default=512)
    chunk_overlap: int = Field(default=50)

    # MCP Settings
    mcp_enabled: bool = Field(default=False)
    mcp_timeout_seconds: int = Field(default=30)

    # Async Execution Settings
    job_queue_enabled: bool = Field(default=False)
    job_max_retries: int = Field(default=3)
    job_timeout_seconds: int = Field(default=300)

    # Phase 6C — Reliability & Observability
    stuck_job_detection_enabled: bool = Field(default=True)
    stuck_job_max_age_seconds: float = Field(default=3600.0)
    stuck_job_max_claim_age_seconds: float = Field(default=600.0)
    stuck_job_max_execution_time_seconds: float = Field(default=1800.0)
    stuck_job_max_recoveries: int = Field(default=5)
    worker_heartbeat_interval_seconds: int = Field(default=30)
    worker_recovery_scan_interval_seconds: int = Field(default=60)

    # Phase 6F — Tool health (bounded evidence windows and thresholds)
    tool_health_window_size: int = Field(default=20)
    tool_health_min_samples: int = Field(default=3)
    tool_health_degraded_failure_rate: float = Field(default=0.34)
    tool_health_unavailable_failure_rate: float = Field(default=0.75)
    tool_health_degraded_consecutive_failures: int = Field(default=2)
    tool_health_unavailable_consecutive_failures: int = Field(default=4)
    tool_health_recovery_samples: int = Field(default=2)

    # Phase 6G — Tool circuit breaker (fast-fail around repeatedly failing tools)
    tool_circuit_failure_threshold: int = Field(default=5)
    tool_circuit_failure_window_seconds: float = Field(default=60.0)
    tool_circuit_cooldown_seconds: float = Field(default=30.0)
    tool_circuit_max_probes_per_open: int = Field(default=3)

    # Phase 6G — Worker capacity awareness (application-level, bounded)
    worker_capacity: int = Field(default=1)
    worker_capacity_stale_after_seconds: int = Field(default=90)

    # P2 hardening — Worker metrics exposure. Each worker process registers
    # event counters/histograms (worker_events_total, job_duration_seconds,
    # queue_jobs_*, llm_*, ...) in its own registry, which the API's /metrics
    # surface cannot see. Workers expose their registry on this HTTP port so
    # Prometheus can scrape each worker directly (aegisforge-workers job).
    # Set to 0 to disable the endpoint.
    worker_metrics_port: int = Field(default=9100)

    # Approval Settings
    approval_required_risk_levels: str = Field(default="high,critical")
    approval_timeout_hours: int = Field(default=24)

    # CORS Settings
    cors_origins: str = Field(default="http://localhost:3000")

    # Evaluation Settings
    llm_critic_enabled: bool = Field(default=True)

    # Phase 5 — Multi-agent execution
    workflow_execution_mode: str = Field(default="auto")  # auto | serial | parallel
    max_parallel_tasks: int = Field(default=4)
    task_default_timeout_seconds: int = Field(default=120)
    task_default_max_retries: int = Field(default=2)

    # Phase 5 — Advanced RAG (hybrid retrieval)
    # Evidence gate (see aegisforge.rag.relevance).  Defaults are calibrated for the
    # DETERMINISTIC embedding provider only (scripts/calibrate_retrieval.py); recalibrate for any real model.
    rag_answerability_enabled: bool = Field(default=True)
    # None = auto: the calibrated value for the deterministic provider; for any other
    # embedding provider the gate is DISABLED (with a warning) until you calibrate and set this.
    rag_min_vector_score: float | None = Field(default=None, ge=0.0, le=1.0)
    rag_min_term_coverage: float = Field(default=0.5, ge=0.0, le=1.0)
    rag_min_matched_terms: int = Field(default=3, ge=0)
    rag_hybrid_enabled: bool = Field(default=False)
    # Distributed tracing (OpenTelemetry). Off unless enabled AND an OTLP/HTTP endpoint is set.
    otel_enabled: bool = Field(default=False)
    otel_exporter_otlp_endpoint: str = Field(default="")  # e.g. http://otel-collector:4318
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    rag_reranker: str = Field(default="deterministic")  # deterministic | llm
    rag_query_expansion_enabled: bool = Field(default=False)
    rag_query_expansion_max: int = Field(default=3)
    rag_fusion_candidates: int = Field(default=60)
    rag_context_max_tokens: int = Field(default=2000)
    rag_lexical_top_k: int = Field(default=10)

    # Phase 5 — MCP ecosystem
    mcp_catalog_json: str = Field(
        default="",
        description="JSON array of MCPServerConfig-like dicts (no secrets). Secrets come from env.",
    )
    mcp_health_check_interval_seconds: int = Field(default=60)

    # Rate Limiting Settings
    # Public self-registration drops users into the shared default organization.
    # None = auto: open in development/test, CLOSED in production (invite-only
    # onboarding is the intended production model).  Set explicitly to override.
    registration_enabled: bool | None = Field(default=None)
    # The built-in knowledge.search tool ships a SAMPLE knowledge base of invented
    # policies. None = auto: enabled in development/test. It is NEVER served in
    # production, and explicitly enabling it there stops the process from starting.
    sample_knowledge_enabled: bool | None = Field(default=None)
    invitation_expiry_hours: int = Field(default=72, ge=1, le=24 * 30)
    # Invitation delivery: none | file (development outbox only) | smtp
    invitation_delivery: str = Field(default="none")
    invitation_outbox_dir: str = Field(default="invitation_outbox")
    public_app_url: str = Field(default="http://localhost:3000")
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=587)
    smtp_username: str = Field(default="")
    smtp_password: str = Field(default="")
    smtp_from: str = Field(default="")
    smtp_starttls: bool = Field(default=True)
    rate_limit_enabled: bool = Field(default=False)
    rate_limit_max_requests: int = Field(default=300)
    rate_limit_window_seconds: int = Field(default=60)
    rate_limit_auth_max_requests: int = Field(default=600)
    rate_limit_exempt_paths: str = Field(default="/metrics,/api/v1/health,/docs,/redoc,/openapi.json")

    @model_validator(mode="after")
    def _validate_production_security(self) -> Settings:
        """Fail fast on insecure production configuration (WS4).

        A production process must never start with a placeholder/short
        SECRET_KEY (every JWT, session, and signed value would be forgeable)
        or with debug mode enabled.  Development and test environments keep
        working defaults so the local loop is unaffected.
        """
        environment = (self.environment or "").strip().lower()
        if environment not in _PRODUCTION_ENVIRONMENTS:
            return self

        key = (self.secret_key or "").strip()
        lowered = key.lower()
        placeholder = (
            key in _INSECURE_SECRET_KEYS
            or "change-me" in lowered
            or "changeme" in lowered
            or "change_me" in lowered
            or "dev-secret" in lowered
        )
        if placeholder:
            raise ValueError(
                "Refusing to start: SECRET_KEY is a placeholder/insecure value "
                "while environment=production. Generate one with "
                "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"` "
                "and set SECRET_KEY."
            )
        if len(key) < _MIN_PRODUCTION_SECRET_LENGTH:
            message = (
                f"Refusing to start: SECRET_KEY must be at least "
                f"{_MIN_PRODUCTION_SECRET_LENGTH} characters in production "
                f"(got {len(key)})."
            )
            raise ValueError(message)
        if self.debug:
            raise ValueError(
                "Refusing to start: DEBUG must be false when environment=production."
            )
        method = (self.invitation_delivery or "").lower()
        if method not in ("none", "file", "smtp"):
            raise ValueError(
                f"Refusing to start: INVITATION_DELIVERY={self.invitation_delivery!r} is not one of none|smtp "
                "(file is development-only)."
            )
        if method == "smtp" and not (self.smtp_host and self.smtp_from):
            raise ValueError(
                "Refusing to start: INVITATION_DELIVERY=smtp requires SMTP_HOST and SMTP_FROM "
                "when environment=production."
            )
        if (self.invitation_delivery or "").lower() == "file":
            raise ValueError(
                "Refusing to start: INVITATION_DELIVERY=file is a development-only outbox and is not "
                "allowed when environment=production."
            )
        for name, url in (("LLM_BASE_URL", self.llm_base_url), ("EMBEDDING_BASE_URL", self.embedding_base_url)):
            # The API key is sent to this address, so it must not travel in clear text.
            if url and not url.strip().lower().startswith("https://"):
                raise ValueError(f"Refusing to start: {name} must use https when environment=production.")
        if self.sample_knowledge_enabled is True:
            raise ValueError(
                "Refusing to start: SAMPLE_KNOWLEDGE_ENABLED=true is not allowed when "
                "environment=production (the sample knowledge base contains invented policies)."
            )
        if not self.rate_limit_enabled:
            logger.warning(
                "SECURITY: rate limiting is DISABLED in production "
                "(rate_limit_enabled=false) — set RATE_LIMIT_ENABLED=true."
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def get_model_provider_from_settings(settings: Settings | None = None):  # type: ignore[no-untyped-def]
    """Create a ModelProvider from settings. Returns None if not configured for real LLM."""
    from aegisforge.llm.providers import get_model_provider

    settings = settings or get_settings()

    # Only create a real provider if an API key is configured
    if settings.llm_provider == "deterministic" or not settings.llm_api_key:
        return None

    try:
        options: dict[str, str] = {"api_key": settings.llm_api_key}
        if settings.llm_provider == "openai":
            # Anthropic keeps its own default endpoint and model.
            options["base_url"] = settings.llm_base_url
            options["model"] = settings.llm_model
        return get_model_provider(settings.llm_provider, **options)
    except Exception as exc:
        logger.warning("Failed to create model provider: %s", exc)
        return None


def public_registration_allowed(settings: Settings) -> bool:
    """Whether unauthenticated self-registration is permitted (fails closed in production)."""
    if settings.registration_enabled is not None:
        return settings.registration_enabled
    return (settings.environment or "").strip().lower() not in _PRODUCTION_ENVIRONMENTS


def sample_knowledge_allowed(settings: Settings) -> bool:
    """Whether the built-in sample knowledge base may be served (fails closed in production)."""
    if (settings.environment or "").strip().lower() in _PRODUCTION_ENVIRONMENTS:
        return False  # production never serves synthetic knowledge, whatever the flags say
    if settings.sample_knowledge_enabled is not None:
        return settings.sample_knowledge_enabled
    return True
