"""/auth/me capabilities and invitation delivery (SMTP is mocked: NOT verified against a real server)."""
from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from aegisforge.config import Settings
from aegisforge.services.invitation_delivery import build_link, deliver_invitation
from tests.test_org_onboarding import _h, _invite, _onboard, _provision
from tests.test_security_phase42 import _make_app


def _s(**kw):
    return Settings(_env_file=None, database_url="sqlite:///:memory:", secret_key="x" * 40, **kw)


def test_me_reports_server_computed_capabilities_per_role():
    client, settings = _make_app()
    platform, org, owner, _ = _provision(client, settings)
    admin = _onboard(client, owner, org, "admin@acme.com", "org_admin")
    member = _onboard(client, owner, org, "member@acme.com", "member")
    viewer = _onboard(client, owner, org, "viewer@acme.com", "viewer")

    def me(tok):
        r = client.get("/api/v1/auth/me", headers=_h(tok))
        assert r.status_code == 200
        return r.json()

    o = me(owner)
    assert o["role"] == "org_owner" and o["can_manage_members"] and o["can_execute"]
    assert set(o["grantable_roles"]) == {"org_owner", "org_admin", "member", "viewer"}
    a = me(admin)
    assert a["can_manage_members"] and set(a["grantable_roles"]) == {"member", "viewer"}
    m = me(member)
    assert m["can_execute"] and not m["can_manage_members"] and m["grantable_roles"] == []
    v = me(viewer)
    assert not v["can_execute"] and not v["can_manage_members"] and v["organization_name"] == "Acme"
    assert client.get("/api/v1/auth/me").status_code == 401
    assert me(platform)["role"] == "platform_admin"


def test_delivery_none_returns_token_and_reports_not_delivered():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    body = _invite(client, owner, org, "n@acme.com", "member").json()
    assert body["token"] and body["delivery"] == {"method": "none", "status": "not_delivered", "detail": body["delivery"]["detail"]}


def test_file_outbox_writes_link_only_to_the_outbox_and_not_to_logs(tmp_path, caplog):
    s = _s(invitation_delivery="file", invitation_outbox_dir=str(tmp_path), public_app_url="https://app.example.com/")
    with caplog.at_level(logging.DEBUG):
        res = deliver_invitation(s, invitation_id="inv-1", email="a@b.com", org_name="Acme", role="member", token="SECRET-TOKEN-123")
    assert res.method == "file" and res.status == "sent"
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["link"] == "https://app.example.com/accept-invitation#token=SECRET-TOKEN-123"
    assert "SECRET-TOKEN-123" not in caplog.text


def test_smtp_sends_message_with_link_and_never_logs_token(caplog):
    s = _s(invitation_delivery="smtp", smtp_host="smtp.example.com", smtp_from="no-reply@example.com",
           smtp_username="u", smtp_password="p", public_app_url="https://app.example.com")
    with patch("aegisforge.services.invitation_delivery.smtplib.SMTP") as smtp_cls, caplog.at_level(logging.DEBUG):
        server = MagicMock()
        smtp_cls.return_value.__enter__.return_value = server
        res = deliver_invitation(s, invitation_id="inv-2", email="a@b.com", org_name="Acme", role="viewer", token="TOK-XYZ-789")
    assert (res.method, res.status) == ("smtp", "sent")
    server.starttls.assert_called_once()
    server.login.assert_called_once_with("u", "p")
    msg = server.send_message.call_args[0][0]
    assert msg["To"] == "a@b.com" and "TOK-XYZ-789" in msg.get_content()
    assert "TOK-XYZ-789" not in caplog.text


def test_smtp_failure_is_reported_not_raised_and_token_not_leaked(caplog):
    s = _s(invitation_delivery="smtp", smtp_host="smtp.example.com", smtp_from="x@example.com")
    with patch("aegisforge.services.invitation_delivery.smtplib.SMTP", side_effect=OSError("boom TOK-LEAK")), caplog.at_level(logging.DEBUG):
        res = deliver_invitation(s, invitation_id="inv-3", email="a@b.com", org_name="A", role="member", token="TOK-LEAK")
    assert res.status == "failed" and "TOK-LEAK" not in res.detail
    assert "TOK-LEAK" not in caplog.text


def test_smtp_unconfigured_is_failed_not_sent():
    res = deliver_invitation(_s(invitation_delivery="smtp"), invitation_id="i", email="a@b.com", org_name="A", role="member", token="t")
    assert res.status == "failed"


def test_unknown_method_fails_closed():
    assert deliver_invitation(_s(invitation_delivery="carrier-pigeon"), invitation_id="i", email="a@b.com", org_name="A", role="member", token="t").status == "failed"


def test_production_refuses_file_outbox():
    with pytest.raises(ValueError, match="INVITATION_DELIVERY=file"):
        _s(environment="production", debug=False, rate_limit_enabled=True, invitation_delivery="file")


def test_build_link_trims_trailing_slash():
    assert build_link(_s(public_app_url="https://x.io/"), "T") == "https://x.io/accept-invitation#token=T"


def test_api_omits_token_when_email_was_actually_sent():
    client, settings = _make_app()
    _, org, owner, _ = _provision(client, settings)
    settings.invitation_delivery, settings.smtp_host, settings.smtp_from = "smtp", "smtp.example.com", "x@example.com"
    with patch("aegisforge.services.invitation_delivery.smtplib.SMTP"):
        body = _invite(client, owner, org, "mail@acme.com", "member").json()
    assert body["delivery"]["status"] == "sent" and body["token"] is None



def test_owner_invitation_at_provisioning_uses_the_configured_delivery():
    """Found in the browser run: provisioning returned the token and never emailed it."""
    from tests.test_org_onboarding import _user

    client, settings = _make_app()
    platform = _user(client, settings, "root@platform.com", "Root", role="platform_admin", organization_id="platform")
    settings.invitation_delivery, settings.smtp_host, settings.smtp_from = "smtp", "smtp.example.com", "x@example.com"
    with patch("aegisforge.services.invitation_delivery.smtplib.SMTP") as smtp_cls:
        server = MagicMock()
        smtp_cls.return_value.__enter__.return_value = server
        r = client.post("/api/v1/organizations", json={"name": "Beta", "owner_email": "own@beta.com"}, headers=_h(platform))
    assert r.status_code == 201, r.text
    inv = r.json()["owner_invitation"]
    assert inv["delivery"]["status"] == "sent" and inv["token"] is None
    assert server.send_message.call_args[0][0]["To"] == "own@beta.com"

def test_production_refuses_unusable_delivery_configuration():
    prod = {"environment": "production", "debug": False, "rate_limit_enabled": True}
    with pytest.raises(ValueError, match="SMTP_HOST and SMTP_FROM"):
        _s(**prod, invitation_delivery="smtp")
    with pytest.raises(ValueError, match="not one of"):
        _s(**prod, invitation_delivery="carrier-pigeon")
    assert _s(**prod, invitation_delivery="none").invitation_delivery == "none"  # explicit manual sharing is allowed
    assert _s(**prod, invitation_delivery="smtp", smtp_host="smtp.example.com", smtp_from="x@example.com")


def test_link_uses_fragment_so_the_token_never_reaches_servers_or_referers():
    link = build_link(_s(public_app_url="https://app.example.com"), "TOK")
    assert "#token=TOK" in link and "?" not in link


def test_outbox_file_is_private_on_posix(tmp_path):
    import os
    import stat

    s = _s(invitation_delivery="file", invitation_outbox_dir=str(tmp_path / "box"))
    deliver_invitation(s, invitation_id="inv-9", email="a@b.com", org_name="A", role="member", token="T")
    f = next((tmp_path / "box").glob("*.json"))
    if os.name != "nt":  # Windows ignores POSIX modes
        assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_outbox_dir_is_gitignored():
    from pathlib import Path

    assert "invitation_outbox/" in Path(".gitignore").read_text()


def test_invitation_secret_appears_only_in_the_single_creation_response(caplog):
    """Full lifecycle with all logging captured: the token must not leak anywhere else."""
    from aegisforge.db.models import AuditEventModel
    from aegisforge.db.session import get_session_factory
    from tests.test_org_onboarding import _accept

    client, settings = _make_app()
    with caplog.at_level(logging.DEBUG):
        _, org, owner, _ = _provision(client, settings)
        created = _invite(client, owner, org, "leak@acme.com", "member")
        token = created.json()["token"]
        assert token and token in created.text  # the one place it is allowed to appear

        other_responses = [
            client.get(f"/api/v1/organizations/{org}/invitations", headers=_h(owner)),
            client.get(f"/api/v1/organizations/{org}/members", headers=_h(owner)),
            client.get("/api/v1/audit", headers=_h(owner)),
            _accept(client, "not-the-token-0123456789-abcdefghij"),  # error path must not echo input
        ]
        accepted = _accept(client, token)
        assert accepted.status_code == 201
        other_responses += [accepted, _accept(client, token)]  # replay -> uniform error

    for r in other_responses:
        assert token not in r.text
    assert token not in caplog.text, "token leaked into application logs"
    assert "not-the-token" not in caplog.text
    db = get_session_factory(settings)()
    try:
        assert all(token not in (e.event_metadata or "") for e in db.query(AuditEventModel).all())
    finally:
        db.close()
