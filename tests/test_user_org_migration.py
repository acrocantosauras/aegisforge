"""Existing-user -> organization migration: dry-run default, conflicts, idempotency, rollback."""
from __future__ import annotations

import json
import subprocess
import sys
import uuid

import pytest

from aegisforge.config import Settings
from aegisforge.db.base import Base
from aegisforge.db.models import (
    AuditEventModel,
    DocumentModel,
    OrganizationModel,
    RequestModel,
    UserModel,
)
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.services import user_org_migration as mig


@pytest.fixture()
def env(tmp_path):
    url = f"sqlite:///{tmp_path / 'mig.db'}"
    settings = Settings(_env_file=None, environment="test", database_url=url, secret_key="x" * 40)
    get_engine.cache_clear()
    Base.metadata.create_all(bind=get_engine(url))
    with get_session_factory(settings)() as s:
        s.add_all([OrganizationModel(id="org-a", name="A"), OrganizationModel(id="org-off", name="Off", is_active=False)])
        s.commit()
        yield s, url


def _user(s, email, org="default-org", role="user", active=True):
    u = UserModel(id=str(uuid.uuid4()), organization_id=org, email=email, password_hash="x", full_name=email, role=role, is_active=active)
    s.add(u)
    s.commit()
    return u


def _map(*items):
    return mig.normalize_mapping([{"email": e, "organization_id": o, "role": r} for e, o, r in items])


def _statuses(p):
    return {e.email: e.status for e in p.entries}


def test_plan_is_read_only_and_classifies_every_case(env):
    s, _ = env
    _user(s, "ready@x.com")
    _user(s, "done@x.com", org="org-a", role="member")
    _user(s, "diffrole@x.com", org="org-a", role="viewer")
    _user(s, "other@x.com", org="org-b-elsewhere")
    _user(s, "inactive@x.com", active=False)
    _user(s, "elev@x.com")
    _user(s, "dup@x.com")
    mapping = _map(
        ("ready@x.com", "org-a", "member"), ("done@x.com", "org-a", "member"), ("diffrole@x.com", "org-a", "member"),
        ("other@x.com", "org-a", "member"), ("inactive@x.com", "org-a", "member"), ("ghost@x.com", "org-a", "member"),
        ("ready@x.com".replace("ready", "norg"), "org-missing", "member"), ("elev@x.com", "org-a", "org_owner"),
        ("dup@x.com", "org-a", "member"), ("dup@x.com", "org-a", "viewer"),
        ("ready@x.com".replace("ready", "badrole"), "org-a", "platform_admin"),
    )
    _user(s, "norg@x.com")
    _user(s, "badrole@x.com")
    before = {u.email: (u.organization_id, u.role) for u in s.query(UserModel).all()}
    st = _statuses(mig.plan(s, mapping))
    assert st["ready@x.com"] == "ready"
    assert st["done@x.com"] == "already_applied"
    assert st["diffrole@x.com"] == "conflict_role"
    assert st["other@x.com"] == "conflict_other_org"
    assert st["inactive@x.com"] == "inactive_user"
    assert st["ghost@x.com"] == "unknown_user"
    assert st["norg@x.com"] == "unknown_org"
    assert st["elev@x.com"] == "elevated_role_not_allowed"
    assert st["dup@x.com"] == "duplicate_mapping"
    assert st["badrole@x.com"] == "invalid_role"
    assert before == {u.email: (u.organization_id, u.role) for u in s.query(UserModel).all()}, "plan must not write"


def test_inactive_organization_is_rejected(env):
    s, _ = env
    _user(s, "u@x.com")
    assert _statuses(mig.plan(s, _map(("u@x.com", "org-off", "member"))))["u@x.com"] == "unknown_org"


def test_owner_and_admin_only_with_explicit_flag(env):
    s, _ = env
    _user(s, "o@x.com")
    m = _map(("o@x.com", "org-a", "org_owner"))
    assert _statuses(mig.plan(s, m))["o@x.com"] == "elevated_role_not_allowed"
    assert _statuses(mig.plan(s, m, allow_elevated=True))["o@x.com"] == "ready"


def test_apply_is_audited_and_idempotent(env):
    s, _ = env
    u = _user(s, "m@x.com")
    p = mig.plan(s, _map(("m@x.com", "org-a", "member")))
    result = mig.apply(s, p)
    assert result["applied_count"] == 1
    s.refresh(u)
    assert (u.organization_id, u.role) == ("org-a", "member")
    events = s.query(AuditEventModel).filter(AuditEventModel.action == "membership.migrated").all()
    assert len(events) == 1 and events[0].actor_id == mig.MIGRATION_ACTOR
    meta = json.loads(events[0].event_metadata)
    assert meta["from_organization_id"] == "default-org" and meta["to_role"] == "member"
    # second run: nothing to do, nothing written
    p2 = mig.plan(s, _map(("m@x.com", "org-a", "member")))
    assert _statuses(p2)["m@x.com"] == "already_applied"
    assert mig.apply(s, p2)["applied_count"] == 0
    assert s.query(AuditEventModel).filter(AuditEventModel.action == "membership.migrated").count() == 1


def test_only_ready_entries_change_and_conflicts_are_untouched(env):
    s, _ = env
    a = _user(s, "a@x.com")
    b = _user(s, "b@x.com", org="org-z")
    p = mig.plan(s, _map(("a@x.com", "org-a", "viewer"), ("b@x.com", "org-a", "viewer")))
    mig.apply(s, p)
    s.refresh(a)
    s.refresh(b)
    assert a.organization_id == "org-a" and b.organization_id == "org-z"


def test_stale_plan_does_not_overwrite_a_user_who_changed_in_between(env):
    s, _ = env
    u = _user(s, "s@x.com")
    p = mig.plan(s, _map(("s@x.com", "org-a", "member")))
    u.organization_id = "org-elsewhere"  # moved by someone else after planning
    s.commit()
    assert mig.apply(s, p)["applied_count"] == 0
    s.refresh(u)
    assert u.organization_id == "org-elsewhere"


def test_historical_data_warning_counts_owned_records_and_data_is_not_moved(env):
    s, _ = env
    u = _user(s, "h@x.com")
    s.add(RequestModel(id="r1", organization_id="default-org", requested_by=u.id, intent="x"))
    s.add(DocumentModel(id="d1", organization_id="default-org", uploaded_by=u.id, title="t", source="s", content_type="text/plain"))
    s.commit()
    p = mig.plan(s, _map(("h@x.com", "org-a", "member")))
    e = p.entries[0]
    assert (e.owned_requests, e.owned_documents) == (1, 1) and "no longer be visible" in e.detail
    mig.apply(s, p)
    assert s.get(RequestModel, "r1").organization_id == "default-org", "historical data stays put"


def test_rollback_restores_only_users_still_in_migrated_state(env):
    s, _ = env
    a, b = _user(s, "ra@x.com", role="manager"), _user(s, "rb@x.com")
    applied = mig.apply(s, mig.plan(s, _map(("ra@x.com", "org-a", "member"), ("rb@x.com", "org-a", "viewer"))))["applied"]
    b.role = "org_admin"  # changed after migration -> must not be rolled back blindly
    s.commit()
    out = mig.rollback(s, applied)
    s.refresh(a)
    s.refresh(b)
    assert out["restored"] == ["ra@x.com"] and len(out["skipped"]) == 1
    assert (a.organization_id, a.role) == ("default-org", "manager")
    assert (b.organization_id, b.role) == ("org-a", "org_admin")


def test_orphan_memberships_are_reported_not_changed(env):
    s, _ = env
    _user(s, "orph@x.com", org="org-deleted")
    _user(s, "fine@x.com", org="org-a")
    p = mig.plan(s, [])
    assert [o["email"] for o in p.orphan_memberships] == ["orph@x.com"]


def _run(*args):
    return subprocess.run([sys.executable, "scripts/migrate_users_to_orgs.py", *args], capture_output=True, text=True, check=False)


def test_cli_defaults_to_dry_run_and_refuses_execute_without_named_database(env, tmp_path):
    s, url = env
    u = _user(s, "cli@x.com")
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps([{"email": "cli@x.com", "organization_id": "org-a", "role": "member"}]))
    report = tmp_path / "plan.json"
    dry = _run("--database-url", url, "--mapping", str(mapping), "--report", str(report))
    assert dry.returncode == 0 and json.loads(dry.stdout)["dry_run"] is True
    assert json.loads(report.read_text())["counts"] == {"ready": 1}
    s.refresh(u)
    assert u.organization_id == "default-org"
    refused = _run("--database-url", url, "--mapping", str(mapping), "--execute")
    assert refused.returncode == 2 and "confirm-database" in refused.stderr
    s.refresh(u)
    assert u.organization_id == "default-org"
    done = _run("--database-url", url, "--mapping", str(mapping), "--execute", "--confirm-database", "mig.db", "--report", str(report))
    assert done.returncode == 0 and json.loads(done.stdout)["applied_count"] == 1
    s.expire_all()
    assert s.get(UserModel, u.id).organization_id == "org-a"
    back = _run("--database-url", url, "--rollback", str(report), "--execute", "--confirm-database", "mig.db")
    assert back.returncode == 0 and json.loads(back.stdout)["restored"] == ["cli@x.com"]
    s.expire_all()
    assert s.get(UserModel, u.id).organization_id == "default-org"


def test_cli_requires_database_url_and_exactly_one_mode():
    assert _run().returncode == 2
    assert _run("--database-url", "sqlite://").returncode == 2
