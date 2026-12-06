"""Invitation acceptance under real concurrency on PostgreSQL.

Replaces judgement about the SQLite warning in the unit test: here the database
is a real multi-connection server, so the atomic claim and the unique-email
constraint are exercised for real.
"""
from __future__ import annotations

import threading
import uuid

from fastapi.testclient import TestClient

from aegisforge.app import create_app
from aegisforge.auth.roles import PLATFORM_ADMIN
from aegisforge.auth.security import hash_password
from aegisforge.config import Settings
from aegisforge.db.models import AuditEventModel, InvitationModel, UserModel
from aegisforge.db.session import get_engine, get_session_factory

from .conftest import PG_URL, requires_infra

PW = "TestPass123!"


def _client() -> tuple[TestClient, Settings]:
    get_engine.cache_clear()
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url=PG_URL,
        secret_key="integration-secret-key-0123456789abcdef",
    )
    return TestClient(create_app(settings=settings)), settings


def _admin_token(client: TestClient, settings: Settings) -> str:
    email = f"root-{uuid.uuid4().hex[:8]}@example.com"
    with get_session_factory(settings)() as s:
        s.add(
            UserModel(
                id=str(uuid.uuid4()), organization_id="platform", email=email,
                password_hash=hash_password(PW), full_name="Root", role=PLATFORM_ADMIN,
            )
        )
        s.commit()
    return client.post("/api/v1/auth/login", json={"email": email, "password": PW}).json()["access_token"]


def _h(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _accept(client: TestClient, token: str, name: str = "Invitee"):
    return client.post(
        "/api/v1/auth/accept-invitation", json={"token": token, "password": PW, "full_name": name}
    )


def _race(n: int, fn) -> list[int]:
    codes: list[int] = []
    barrier = threading.Barrier(n)

    def run():
        barrier.wait()
        codes.append(fn())

    threads = [threading.Thread(target=run) for _ in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return codes


@requires_infra
class TestInvitationConcurrencyOnPostgres:
    def test_same_token_accepted_concurrently_exactly_once(self):
        client, settings = _client()
        admin = _admin_token(client, settings)
        owner_email = f"owner-{uuid.uuid4().hex[:8]}@example.com"
        body = client.post(
            "/api/v1/organizations", json={"name": "Race Org", "owner_email": owner_email}, headers=_h(admin)
        ).json()
        token = body["owner_invitation"]["token"]

        codes = _race(8, lambda: _accept(client, token).status_code)

        assert sorted(codes) == [201] + [400] * 7, codes
        with get_session_factory(settings)() as s:
            assert s.query(UserModel).filter(UserModel.email == owner_email).count() == 1
            inv = s.get(InvitationModel, body["owner_invitation"]["id"])
            assert inv.accepted_at is not None
            accepted_events = (
                s.query(AuditEventModel)
                .filter(AuditEventModel.action == "invitation.accepted", AuditEventModel.resource_id == inv.id)
                .count()
            )
            assert accepted_events == 1

    def test_two_invitations_for_the_same_email_cannot_both_create_accounts(self):
        """Pending duplicates are rejected via the API; force two rows to prove the DB-level guard."""
        client, settings = _client()
        admin = _admin_token(client, settings)
        email = f"dup-{uuid.uuid4().hex[:8]}@example.com"
        org = client.post(
            "/api/v1/organizations", json={"name": "Dup Org", "owner_email": f"o-{uuid.uuid4().hex[:6]}@example.com"},
            headers=_h(admin),
        ).json()["organization_id"]

        from aegisforge.services.onboarding_service import _issue

        with get_session_factory(settings)() as s:
            actor = s.query(UserModel).filter(UserModel.role == PLATFORM_ADMIN).first()
            _, tok_a = _issue(s, org_id=org, email=email, role="member", actor=actor, expiry_hours=24)
            _, tok_b = _issue(s, org_id=org, email=email, role="viewer", actor=actor, expiry_hours=24)

        codes = _race(2, lambda: None)  # warm barrier machinery
        assert codes == [None, None]
        results: list[int] = []
        barrier = threading.Barrier(2)

        def go(tok):
            barrier.wait()
            results.append(_accept(client, tok).status_code)

        ts = [threading.Thread(target=go, args=(t,)) for t in (tok_a, tok_b)]
        [t.start() for t in ts]
        [t.join() for t in ts]

        assert sorted(results) == [201, 400], results  # never a 500
        with get_session_factory(settings)() as s:
            assert s.query(UserModel).filter(UserModel.email == email).count() == 1
            # The losing invitation was NOT consumed without producing an account.
            unconsumed = s.query(InvitationModel).filter(
                InvitationModel.email == email, InvitationModel.accepted_at.is_(None)
            ).count()
            assert unconsumed == 1

    def test_accept_then_revoke_race_never_leaves_a_usable_revoked_invitation(self):
        client, settings = _client()
        admin = _admin_token(client, settings)
        owner_email = f"owner-{uuid.uuid4().hex[:8]}@example.com"
        body = client.post(
            "/api/v1/organizations", json={"name": "Rev Org", "owner_email": owner_email}, headers=_h(admin)
        ).json()
        org = body["organization_id"]
        owner_acc = _accept(client, body["owner_invitation"]["token"])
        assert owner_acc.status_code == 201
        owner_tok = client.post("/api/v1/auth/login", json={"email": owner_email, "password": PW}).json()["access_token"]

        member_email = f"m-{uuid.uuid4().hex[:8]}@example.com"
        inv = client.post(
            f"/api/v1/organizations/{org}/invitations", json={"email": member_email, "role": "member"}, headers=_h(owner_tok)
        ).json()
        outcome: dict[str, int] = {}
        barrier = threading.Barrier(2)

        def accept():
            barrier.wait()
            outcome["accept"] = _accept(client, inv["token"]).status_code

        def revoke():
            barrier.wait()
            outcome["revoke"] = client.delete(
                f"/api/v1/organizations/{org}/invitations/{inv['id']}", headers=_h(owner_tok)
            ).status_code

        ts = [threading.Thread(target=accept), threading.Thread(target=revoke)]
        [t.start() for t in ts]
        [t.join() for t in ts]

        # Exactly one side wins: accepted (revoke then 404) or revoked (accept then 400).
        assert (outcome["accept"], outcome["revoke"]) in {(201, 404), (400, 204)}, outcome
        with get_session_factory(settings)() as s:
            users = s.query(UserModel).filter(UserModel.email == member_email).count()
            row = s.get(InvitationModel, inv["id"])
            if outcome["accept"] == 201:
                assert users == 1 and row.accepted_at is not None and row.revoked_at is None
            else:
                assert users == 0 and row.revoked_at is not None and row.accepted_at is None
