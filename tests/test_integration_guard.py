"""Regression tests for the disposable-infrastructure guard (Phase D).

``tests/integration/conftest.py`` refuses to let the destructive integration
suite run unless every target is an explicitly declared disposable service.
The guard is safety infrastructure rather than application logic, so its
rejections are locked here: a future refactor must not be able to silently
widen the blast radius back to the shared development database or Redis.

The tests execute the real conftest module under a controlled environment and
call its real ``pytest_sessionstart`` hook — no reimplementation of the logic
is asserted against.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_CONFTEST_PATH = Path(__file__).parent / "integration" / "conftest.py"

_ENV_KEYS = (
    "AEGISFORGE_INTEGRATION_TESTS",
    "AEGISFORGE_TEST_INFRA_DISPOSABLE",
    "AEGISFORGE_TEST_DATABASE_URL",
    "AEGISFORGE_TEST_REDIS_URL",
    "DATABASE_URL",
    "REDIS_URL",
)


def _load_guard(monkeypatch: pytest.MonkeyPatch, **env: str):
    """Load a fresh copy of the integration conftest with ``env`` applied.

    The guard reads ``AEGISFORGE_INTEGRATION_TESTS`` at module import time
    (``REQUIRE_REAL``), so the environment must be set *before* the module is
    executed — hence a fresh load per test instead of a shared import.
    """
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("_guard_under_test", _CONFTEST_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_guard_rejects_missing_disposable_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:55432/aegisforge_ci_test",
        AEGISFORGE_TEST_REDIS_URL="redis://localhost:6401/0",
    )
    with pytest.raises(pytest.UsageError, match="disposable"):
        module.pytest_sessionstart(None)


def test_guard_rejects_missing_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_INFRA_DISPOSABLE="true",
    )
    with pytest.raises(pytest.UsageError, match="AEGISFORGE_TEST_DATABASE_URL"):
        module.pytest_sessionstart(None)


def test_guard_rejects_database_name_without_test(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_INFRA_DISPOSABLE="true",
        AEGISFORGE_TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:5432/aegisforge",
        AEGISFORGE_TEST_REDIS_URL="redis://localhost:6401/0",
    )
    with pytest.raises(pytest.UsageError, match="includes 'test'"):
        module.pytest_sessionstart(None)


def test_guard_rejects_test_url_equal_to_live_database(monkeypatch: pytest.MonkeyPatch) -> None:
    live = "postgresql+psycopg://u:p@localhost:5432/aegisforge_test"
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_INFRA_DISPOSABLE="true",
        AEGISFORGE_TEST_DATABASE_URL=live,
        AEGISFORGE_TEST_REDIS_URL="redis://localhost:6401/0",
        DATABASE_URL=live,
    )
    with pytest.raises(pytest.UsageError, match="must not equal DATABASE_URL"):
        module.pytest_sessionstart(None)


def test_guard_rejects_default_application_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_INFRA_DISPOSABLE="true",
        AEGISFORGE_TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:55432/aegisforge_ci_test",
        AEGISFORGE_TEST_REDIS_URL="redis://localhost:6379/0",
    )
    with pytest.raises(pytest.UsageError, match="separate from the application Redis"):
        module.pytest_sessionstart(None)


def test_guard_rejects_redis_matching_configured_application_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_INFRA_DISPOSABLE="true",
        AEGISFORGE_TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:55432/aegisforge_ci_test",
        AEGISFORGE_TEST_REDIS_URL="redis://localhost:6390/1",
        REDIS_URL="redis://localhost:6390/1",
    )
    with pytest.raises(pytest.UsageError, match="separate from the application Redis"):
        module.pytest_sessionstart(None)


def test_guard_accepts_explicitly_disposable_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="true",
        AEGISFORGE_TEST_INFRA_DISPOSABLE="true",
        AEGISFORGE_TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:55432/aegisforge_ci_test",
        AEGISFORGE_TEST_REDIS_URL="redis://localhost:6401/0",
        DATABASE_URL="postgresql+psycopg://aegisforge:aegisforge@localhost:5432/aegisforge",
        REDIS_URL="redis://localhost:6379/0",
    )
    assert module.pytest_sessionstart(None) is None


def test_guard_inactive_without_integration_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default unit runs must not be blocked by the guard."""
    module = _load_guard(
        monkeypatch,
        AEGISFORGE_INTEGRATION_TESTS="",
    )
    assert module.pytest_sessionstart(None) is None
