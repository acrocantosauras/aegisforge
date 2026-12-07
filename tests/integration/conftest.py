"""Shared fixtures for real-infrastructure integration tests (Phase 4.2).

These tests run ONLY when AEGISFORGE_INTEGRATION_TESTS=true and require
real PostgreSQL+pgvector and Redis (e.g. via docker compose up -d
postgres redis). They are never part of the default unit test run.
"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

import pytest

from aegisforge.db.session import get_engine

REQUIRE_REAL = os.environ.get("AEGISFORGE_INTEGRATION_TESTS", "").lower() == "true"


def _redis_target(url: str) -> tuple[str, int, str]:
    parsed = urlsplit(url)
    return (parsed.hostname or "", parsed.port or 6379, parsed.path or "/0")


def pytest_sessionstart(session: pytest.Session) -> None:
    """Require explicit disposable services before destructive integration tests."""
    if not REQUIRE_REAL:
        return

    database_url = os.environ.get("AEGISFORGE_TEST_DATABASE_URL", "")
    redis_url = os.environ.get("AEGISFORGE_TEST_REDIS_URL", "")
    if os.environ.get("AEGISFORGE_TEST_INFRA_DISPOSABLE", "").lower() != "true":
        raise pytest.UsageError(
            "Real integration tests can truncate PostgreSQL tables and clear Redis keys. "
            "Set AEGISFORGE_TEST_INFRA_DISPOSABLE=true only for disposable test services."
        )
    if not database_url or not redis_url:
        raise pytest.UsageError(
            "Set explicit AEGISFORGE_TEST_DATABASE_URL and "
            "AEGISFORGE_TEST_REDIS_URL for real integration tests."
        )

    database_name = urlsplit(database_url).path.rstrip("/").rsplit("/", 1)[-1]
    if "test" not in database_name.lower():
        raise pytest.UsageError(
            "AEGISFORGE_TEST_DATABASE_URL must target a database whose name includes 'test'."
        )
    live_database_url = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://aegisforge:aegisforge@localhost:5432/aegisforge",
    )
    if database_url == live_database_url:
        raise pytest.UsageError("The integration test database must not equal DATABASE_URL.")

    live_redis_urls = {
        os.environ.get("REDIS_URL", ""),
        "redis://localhost:6379/0",
    }
    if any(url and _redis_target(redis_url) == _redis_target(url) for url in live_redis_urls):
        raise pytest.UsageError(
            "The integration test Redis target must be separate from the application Redis."
        )

requires_infra = pytest.mark.skipif(
    not REQUIRE_REAL,
    reason="Real infrastructure tests require AEGISFORGE_INTEGRATION_TESTS=true",
)

PG_URL = os.environ.get("AEGISFORGE_TEST_DATABASE_URL", "")


def _resolve_test_redis_url() -> str:
    """Resolve the Redis URL for integration tests without echoing secrets.

    The destructive integration fixture requires a dedicated endpoint; it
    never falls back to the application's Redis URL or localhost default.
    """
    return os.environ.get("AEGISFORGE_TEST_REDIS_URL", "")


REDIS_URL = _resolve_test_redis_url()


@pytest.fixture(scope="session")
def pg_engine():
    """Real PostgreSQL engine with schema supplied by migrations."""
    engine = get_engine(PG_URL)
    yield engine
    engine.dispose()


@pytest.fixture()
def pg_session_factory(pg_engine):
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)


@pytest.fixture()
def redis_client():
    import redis as redis_lib

    client = redis_lib.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )
    client.ping()
    # Start clean: stale keys from previous runs must not interfere.
    for pattern in [
        "aegisforge:jobs",
        "aegisforge:job:*",
        "aegisforge:idempotency:*",
        "aegisforge:active_claims",
        "aegisforge:workers",
        "ratelimit:*",
    ]:
        for key in client.keys(pattern):
            client.delete(key)
    yield client
    # Clean up test keys
    for pattern in [
        "aegisforge:jobs",
        "aegisforge:job:*",
        "aegisforge:idempotency:*",
        "aegisforge:active_claims",
        "aegisforge:workers",
        "ratelimit:*",
    ]:
        for key in client.keys(pattern):
            client.delete(key)