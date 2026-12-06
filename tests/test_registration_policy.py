"""Registration fails closed in production; open in dev/test unless overridden."""
from __future__ import annotations

from aegisforge.config import Settings, public_registration_allowed


def _s(**kw):
    return Settings(database_url="sqlite:///:memory:", secret_key="x" * 40, **kw)


def test_policy_defaults():
    assert public_registration_allowed(_s(environment="development"))
    assert public_registration_allowed(_s(environment="test"))
    assert not public_registration_allowed(_s(environment="production", debug=False, rate_limit_enabled=True))


def test_explicit_override_wins():
    assert not public_registration_allowed(_s(environment="development", registration_enabled=False))
    assert public_registration_allowed(_s(environment="production", registration_enabled=True, debug=False, rate_limit_enabled=True))


def test_endpoint_rejects_when_disabled():
    from fastapi.testclient import TestClient

    from aegisforge.app import create_app
    from aegisforge.db.base import Base
    from aegisforge.db.session import get_engine

    get_engine.cache_clear()
    settings = Settings(database_url="sqlite:///:memory:", secret_key="test-secret", environment="test", registration_enabled=False)
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    client = TestClient(create_app(settings=settings))
    r = client.post("/api/v1/auth/register", json={"email": "a@test.com", "password": "TestPass123!", "full_name": "A"})
    assert r.status_code == 403
