"""Authorization hardening: shared-org audit privacy and request status control."""
from __future__ import annotations

from tests.test_security_phase42 import _make_app, _user


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_audit_not_visible_to_other_user_in_same_org():
    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A")
    b = _user(client, settings, "b@test.com", "B")
    rid = client.post("/api/v1/requests", json={"intent": "secret intent"}, headers=_h(a)).json()["id"]
    client.post(f"/api/v1/execution/requests/{rid}/execute", headers=_h(a))
    own = client.get("/api/v1/audit", headers=_h(a)).json()["events"]
    other = client.get("/api/v1/audit", headers=_h(b)).json()["events"]
    legacy_other = client.get("/api/v1/audit/events", headers=_h(b)).json()
    assert own, "owner should see own audit events"
    assert other == [] and legacy_other == []


def test_manager_sees_org_audit():
    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A")
    m = _user(client, settings, "m@test.com", "M", role="manager")
    rid = client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(a)).json()["id"]
    client.post(f"/api/v1/execution/requests/{rid}/execute", headers=_h(a))
    assert client.get("/api/v1/audit", headers=_h(m)).json()["events"]


def test_status_patch_only_allows_cancel_and_not_from_terminal():
    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A")
    rid = client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(a)).json()["id"]
    url = f"/api/v1/requests/{rid}/status"
    assert client.patch(url, json={"status": "completed"}, headers=_h(a)).status_code == 422
    assert client.get(f"/api/v1/requests/{rid}", headers=_h(a)).json()["status"] != "completed"
    assert client.patch(url, json={"status": "cancelled"}, headers=_h(a)).status_code == 200
    assert client.patch(url, json={"status": "cancelled"}, headers=_h(a)).status_code == 409


def test_cancelled_is_sticky_against_engine_writes():
    from aegisforge.db.models import RequestModel
    from aegisforge.db.session import get_session_factory
    from aegisforge.domain.models import RequestStatus
    from aegisforge.services.request_service import update_request_status

    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A")
    rid = client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(a)).json()["id"]
    assert client.patch(f"/api/v1/requests/{rid}/status", json={"status": "cancelled"}, headers=_h(a)).status_code == 200
    db = get_session_factory(settings)()
    try:
        update_request_status(db, rid, RequestStatus.EXECUTING)
        update_request_status(db, rid, RequestStatus.COMPLETED)
        assert db.get(RequestModel, rid).status == "cancelled"
    finally:
        db.close()


def test_cannot_execute_cancelled_request():
    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A")
    rid = client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(a)).json()["id"]
    client.patch(f"/api/v1/requests/{rid}/status", json={"status": "cancelled"}, headers=_h(a))
    r = client.post(f"/api/v1/execution/requests/{rid}/execute", headers=_h(a))
    assert r.status_code == 409
    assert client.post(f"/api/v1/execution/requests/{rid}/execute-async", headers=_h(a)).status_code == 409
    assert client.get(f"/api/v1/requests/{rid}", headers=_h(a)).json()["status"] == "cancelled"


def test_collector_concurrent_use_and_bound():
    import threading

    from aegisforge.observability.tracing import MetricsCollector

    c = MetricsCollector()
    c.MAX_RECORDS = 50
    errs = []

    def writer(k):
        try:
            for i in range(200):
                c.create(f"{k}-{i}")
        except Exception as e:  # pragma: no cover
            errs.append(e)

    def reader():
        try:
            for _ in range(200):
                c.get_summary({"x"})
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=writer, args=(k,)) for k in range(4)] + [threading.Thread(target=reader) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert len(c._metrics) <= 50
