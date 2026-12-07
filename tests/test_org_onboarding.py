"""Invite-only onboarding lifecycle, role escalation and invitation security."""
from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

from aegisforge.db.models import AuditEventModel, InvitationModel
from aegisforge.db.session import get_session_factory
from tests.test_security_phase42 import _make_app, _user

PW = "TestPass123!"


def _h(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


def _login(client, email, password=PW):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    return r.json()["access_token"]


def _accept(client, token, email_hint="x", password=PW, name="Invitee"):
    return client.post("/api/v1/auth/accept-invitation", json={"token": token, "password": password, "full_name": name})


def _provision(client, settings, owner_email="owner@acme.com", org_name="Acme"):
    platform = _user(client, settings, "root@platform.com", "Root", role="platform_admin", organization_id="platform")
    r = client.post("/api/v1/organizations", json={"name": org_name, "owner_email": owner_email}, headers=_h(platform))
    assert r.status_code == 201, r.text
    body = r.json()
    acc = _accept(client, body["owner_invitation"]["token"])
    assert acc.status_code == 201, acc.text
    return platform, body["organization_id"], _login(client, owner_email), body


def _invite(client, tok, org, email, role):
    return client.post(f"/api/v1/organizations/{org}/invitations", json={"email": email, "role": role}, headers=_h(tok))


def _onboard(client, owner_tok, org, email, role):
    r = _invite(client, owner_tok, org, email, role)
    assert r.status_code == 201, r.text
    assert _accept(client, r.json()["token"]).status_code == 201
    return _login(client, email)


def test_only_platform_admin_can_provision_org():
    client, settings = _make_app()
    user = _user(client, settings, "u@test.com", "U")
    r = client.post("/api/v1/organizations", json={"name": "X", "owner_email": "o@x.com"}, headers=_h(user))
    assert r.status_code == 403
    assert client.post("/api/v1/organizations", json={"name": "X", "owner_email": "o@x.com"}).status_code == 401


def test_full_lifecycle_owner_invites_and_roles():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    admin = _onboard(client, owner, org, "admin@acme.com", "org_admin")
    member = _onboard(client, owner, org, "member@acme.com", "member")
    viewer = _onboard(client, owner, org, "viewer@acme.com", "viewer")
    members = client.get(f"/api/v1/organizations/{org}/members", headers=_h(owner)).json()
    assert {m["role"] for m in members} == {"org_owner", "org_admin", "member", "viewer"}
    # Authorization by role
    assert client.get(f"/api/v1/organizations/{org}/members", headers=_h(admin)).status_code == 200
    assert client.get(f"/api/v1/organizations/{org}/members", headers=_h(member)).status_code == 403
    assert client.get(f"/api/v1/organizations/{org}/members", headers=_h(viewer)).status_code == 403
    assert _invite(client, member, org, "z@acme.com", "viewer").status_code == 403


def test_invitation_token_single_use_and_wrong_token():
    client, settings = _make_app()
    platform = _user(client, settings, "root@platform.com", "Root", role="platform_admin", organization_id="platform")
    body = client.post("/api/v1/organizations", json={"name": "A", "owner_email": "o@a.com"}, headers=_h(platform)).json()
    tok = body["owner_invitation"]["token"]
    assert _accept(client, tok + "x").status_code == 400
    assert _accept(client, "A" * 43).status_code == 400
    assert _accept(client, tok).status_code == 201
    assert _accept(client, tok).status_code == 400


def _make_file_db_app(tmp_path):
    """App on a temp-file SQLite database.

    In-memory SQLite uses a single shared connection (StaticPool), so concurrent
    requests interleave their transactions on it and a loser's rollback can break
    the winner's commit. A file database gives each thread its own connection and
    SQLite serializes the writers, which makes a real race deterministic.
    """
    from fastapi.testclient import TestClient

    from aegisforge.app import create_app
    from aegisforge.config import Settings
    from aegisforge.db.models import Base
    from aegisforge.db.session import get_engine

    get_engine.cache_clear()
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'race.db').as_posix()}",
        secret_key="test-secret",
        environment="test",
    )
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    return TestClient(create_app(settings=settings)), settings


def test_concurrent_acceptance_only_one_wins(tmp_path):
    client, settings = _make_file_db_app(tmp_path)
    platform = _user(client, settings, "root@platform.com", "Root", role="platform_admin", organization_id="platform")
    tok = client.post("/api/v1/organizations", json={"name": "A", "owner_email": "o@a.com"}, headers=_h(platform)).json()["owner_invitation"]["token"]
    codes: list[int] = []

    def go():
        codes.append(_accept(client, tok).status_code)

    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(codes).count(201) == 1, codes


def test_expired_and_revoked_invitations_rejected():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    r = _invite(client, owner, org, "late@acme.com", "member").json()
    db = get_session_factory(settings)()
    try:
        inv = db.get(InvitationModel, r["id"])
        inv.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert _accept(client, r["token"]).status_code == 400
    r2 = _invite(client, owner, org, "rev@acme.com", "member").json()
    assert client.delete(f"/api/v1/organizations/{org}/invitations/{r2['id']}", headers=_h(owner)).status_code == 204
    assert _accept(client, r2["token"]).status_code == 400
    assert client.delete(f"/api/v1/organizations/{org}/invitations/{r2['id']}", headers=_h(owner)).status_code == 404


def test_token_never_stored_or_listed_or_audited():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    r = _invite(client, owner, org, "s@acme.com", "member").json()
    token = r["token"]
    listing = client.get(f"/api/v1/organizations/{org}/invitations", headers=_h(owner))
    assert token not in listing.text and "token" not in listing.json()[0]
    db = get_session_factory(settings)()
    try:
        row = db.get(InvitationModel, r["id"])
        assert row.token_hash != token and token not in row.token_hash
        assert all(token not in json.dumps(e.event_metadata) for e in db.query(AuditEventModel).all())
    finally:
        db.close()


def test_cross_org_administration_is_404():
    client, settings = _make_app()
    platform, _org_a, owner_a, _ = _provision(client, settings)
    body_b = client.post("/api/v1/organizations", json={"name": "B", "owner_email": "ob@b.com"}, headers=_h(platform)).json()
    org_b = body_b["organization_id"]
    assert _invite(client, owner_a, org_b, "x@b.com", "member").status_code == 404
    assert client.get(f"/api/v1/organizations/{org_b}/members", headers=_h(owner_a)).status_code == 404
    assert client.get(f"/api/v1/organizations/{org_b}/invitations", headers=_h(owner_a)).status_code == 404


def test_privilege_escalation_blocked():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    admin = _onboard(client, owner, org, "admin@acme.com", "org_admin")
    _onboard(client, owner, org, "member@acme.com", "member")
    ids = {m["email"]: m["id"] for m in client.get(f"/api/v1/organizations/{org}/members", headers=_h(owner)).json()}
    # admin cannot mint owners/admins, or elevate others
    assert _invite(client, admin, org, "o2@acme.com", "org_owner").status_code == 403
    assert _invite(client, admin, org, "a2@acme.com", "org_admin").status_code == 403
    assert _invite(client, admin, org, "unknown@acme.com", "platform_admin").status_code == 403
    r = client.patch(f"/api/v1/organizations/{org}/members/{ids['member@acme.com']}", json={"role": "org_admin"}, headers=_h(admin))
    assert r.status_code == 403
    # admin cannot touch the owner
    assert client.patch(f"/api/v1/organizations/{org}/members/{ids['owner@acme.com']}", json={"role": "viewer"}, headers=_h(admin)).status_code == 403
    assert client.delete(f"/api/v1/organizations/{org}/members/{ids['owner@acme.com']}", headers=_h(admin)).status_code == 403
    # unknown roles rejected
    assert client.patch(f"/api/v1/organizations/{org}/members/{ids['member@acme.com']}", json={"role": "root"}, headers=_h(owner)).status_code == 403


def test_last_owner_protected_and_removed_member_loses_access():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    member = _onboard(client, owner, org, "member@acme.com", "member")
    ids = {m["email"]: m["id"] for m in client.get(f"/api/v1/organizations/{org}/members", headers=_h(owner)).json()}
    assert client.patch(f"/api/v1/organizations/{org}/members/{ids['owner@acme.com']}", json={"role": "member"}, headers=_h(owner)).status_code == 409
    assert client.delete(f"/api/v1/organizations/{org}/members/{ids['owner@acme.com']}", headers=_h(owner)).status_code == 409
    assert client.get("/api/v1/requests", headers=_h(member)).status_code == 200
    assert client.delete(f"/api/v1/organizations/{org}/members/{ids['member@acme.com']}", headers=_h(owner)).status_code == 204
    assert client.get("/api/v1/requests", headers=_h(member)).status_code == 401


def test_viewer_is_read_only_member_can_work():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    viewer = _onboard(client, owner, org, "v@acme.com", "viewer")
    member = _onboard(client, owner, org, "m@acme.com", "member")
    assert client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(viewer)).status_code == 403
    assert client.get("/api/v1/requests", headers=_h(viewer)).status_code == 200
    assert client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(member)).status_code == 201


def test_existing_user_email_cannot_be_invited_or_hijacked():
    client, settings = _make_app()
    _user(client, settings, "taken@test.com", "T")
    _, org, owner, _ = _provision(client, settings)
    assert _invite(client, owner, org, "taken@test.com", "member").status_code == 409


def test_administrative_actions_are_audited():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    _onboard(client, owner, org, "m@acme.com", "member")
    ids = {m["email"]: m["id"] for m in client.get(f"/api/v1/organizations/{org}/members", headers=_h(owner)).json()}
    client.patch(f"/api/v1/organizations/{org}/members/{ids['m@acme.com']}", json={"role": "viewer"}, headers=_h(owner))
    _invite(client, owner, org, "x@acme.com", "org_owner")
    actions = {e["action"] for e in client.get("/api/v1/audit", headers=_h(owner)).json()["events"]}
    assert {"invitation.created", "invitation.accepted", "membership.role_changed"} <= actions


def test_new_org_users_do_not_see_default_org_data():
    client, settings = _make_app()
    other = _user(client, settings, "d@test.com", "D")
    client.post("/api/v1/requests", json={"intent": "default org secret"}, headers=_h(other))
    _, _org, owner, _ = _provision(client, settings)
    assert client.get("/api/v1/requests", headers=_h(owner)).json() == []


def test_duplicate_pending_invitation_is_rejected_until_revoked():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    first = _invite(client, owner, org, "dup@acme.com", "member")
    assert first.status_code == 201
    again = _invite(client, owner, org, "dup@acme.com", "viewer")
    assert again.status_code == 409 and "pending invitation" in again.json()["detail"]
    # after revocation a new one is allowed, and the old token stays dead
    assert client.delete(f"/api/v1/organizations/{org}/invitations/{first.json()['id']}", headers=_h(owner)).status_code == 204
    second = _invite(client, owner, org, "dup@acme.com", "viewer")
    assert second.status_code == 201
    assert _accept(client, first.json()["token"]).status_code == 400
    assert _accept(client, second.json()["token"]).status_code == 201


def test_expired_pending_invitation_does_not_block_a_new_one():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    r = _invite(client, owner, org, "exp@acme.com", "member").json()
    db = get_session_factory(settings)()
    try:
        db.get(InvitationModel, r["id"]).expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert _invite(client, owner, org, "exp@acme.com", "member").status_code == 201


def test_unauthorized_roles_cannot_list_create_or_revoke():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    member = _onboard(client, owner, org, "m@acme.com", "member")
    viewer = _onboard(client, owner, org, "v@acme.com", "viewer")
    inv = _invite(client, owner, org, "target@acme.com", "member").json()
    for tok in (member, viewer):
        assert client.get(f"/api/v1/organizations/{org}/invitations", headers=_h(tok)).status_code == 403
        assert _invite(client, tok, org, "z@acme.com", "viewer").status_code == 403
        assert client.delete(f"/api/v1/organizations/{org}/invitations/{inv['id']}", headers=_h(tok)).status_code == 403
    assert client.get(f"/api/v1/organizations/{org}/invitations").status_code == 401
    # still usable by its legitimate owner afterwards (nothing was revoked)
    assert _accept(client, inv["token"]).status_code == 201
