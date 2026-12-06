"""Server-side logout / token revocation via per-user token_version."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from aegisforge.db.models import UserModel
from aegisforge.db.session import get_session_factory
from tests.test_security_phase42 import _make_app, _user


def _h(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


def _login(client, email="r@test.com"):
    return client.post("/api/v1/auth/login", json={"email": email, "password": "TestPass123!"}).json()["access_token"]


def test_logout_revokes_all_existing_tokens_and_new_login_works():
    client, settings = _make_app()
    t1 = _user(client, settings, "r@test.com", "R")
    t2 = _login(client)  # a second session/device
    assert client.get("/api/v1/requests", headers=_h(t1)).status_code == 200
    assert client.post("/api/v1/auth/logout", headers=_h(t1)).status_code == 204
    for tok in (t1, t2):
        r = client.get("/api/v1/requests", headers=_h(tok))
        assert r.status_code == 401 and r.json()["detail"] == "Session revoked"
    fresh = _login(client)
    assert client.get("/api/v1/requests", headers=_h(fresh)).status_code == 200


def test_logout_requires_authentication():
    client, _ = _make_app()
    assert client.post("/api/v1/auth/logout").status_code == 401


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _forge(payload: dict, secret: str) -> str:
    h = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = _b64(json.dumps(payload).encode())
    s = _b64(hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest())
    return f"{h}.{p}.{s}"


def test_tokens_issued_before_this_feature_remain_valid_until_first_revocation():
    client, settings = _make_app()
    _user(client, settings, "legacy@test.com", "L")
    with get_session_factory(settings)() as s:
        uid = s.query(UserModel).filter(UserModel.email == "legacy@test.com").one().id
    legacy = _forge({"sub": uid, "exp": int(time.time()) + 600}, settings.secret_key)  # no "tv" claim
    assert client.get("/api/v1/requests", headers=_h(legacy)).status_code == 200
    client.post("/api/v1/auth/logout", headers=_h(legacy))
    assert client.get("/api/v1/requests", headers=_h(legacy)).status_code == 401


def test_malformed_version_claim_is_rejected():
    client, settings = _make_app()
    _user(client, settings, "m@test.com", "M")
    with get_session_factory(settings)() as s:
        uid = s.query(UserModel).filter(UserModel.email == "m@test.com").one().id
    bad = _forge({"sub": uid, "exp": int(time.time()) + 600, "tv": "abc"}, settings.secret_key)
    assert client.get("/api/v1/requests", headers=_h(bad)).status_code == 401


def test_removed_member_tokens_are_revoked():
    from tests.test_org_onboarding import _onboard, _provision

    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    member = _onboard(client, owner, org, "gone@acme.com", "member")
    ids = {m["email"]: m["id"] for m in client.get(f"/api/v1/organizations/{org}/members", headers=_h(owner)).json()}
    assert client.delete(f"/api/v1/organizations/{org}/members/{ids['gone@acme.com']}", headers=_h(owner)).status_code == 204
    assert client.get("/api/v1/requests", headers=_h(member)).status_code == 401
    with get_session_factory(settings)() as s:
        assert s.get(UserModel, ids["gone@acme.com"]).token_version == 1
