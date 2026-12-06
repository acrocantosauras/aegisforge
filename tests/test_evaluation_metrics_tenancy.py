"""Regression: /evaluation/metrics must never aggregate across tenants."""
from __future__ import annotations

from aegisforge.observability.tracing import get_metrics_collector, reset_metrics_collector
from tests.test_security_phase42 import _make_app, _user


def _h(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


def _seed(client, token, failures, duration):
    rid = client.post("/api/v1/requests", json={"intent": "x"}, headers=_h(token)).json()["id"]
    m = get_metrics_collector().create(rid)
    m.failure_count = failures
    m.workflow_duration_ms = duration
    m.final_status = "completed"
    return rid


def _setup():
    reset_metrics_collector()
    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A", organization_id="org-a")
    b = _user(client, settings, "b@test.com", "B", organization_id="org-b")
    _seed(client, a, failures=7, duration=1000)
    _seed(client, a, failures=3, duration=3000)
    _seed(client, b, failures=100, duration=50000)
    return client, settings, a, b


def test_each_org_sees_only_its_own_aggregate():
    client, _, a, b = _setup()
    sa = client.get("/api/v1/evaluation/metrics", headers=_h(a)).json()
    sb = client.get("/api/v1/evaluation/metrics", headers=_h(b)).json()
    assert (sa["count"], sa["total_failures"], sa["avg_workflow_duration_ms"]) == (2, 10, 2000)
    assert (sb["count"], sb["total_failures"], sb["avg_workflow_duration_ms"]) == (1, 100, 50000)


def test_unauthenticated_rejected():
    client, *_ = _setup()
    assert client.get("/api/v1/evaluation/metrics").status_code == 401


def test_org_id_parameter_cannot_override_tenant():
    client, _, a, _b = _setup()
    r = client.get("/api/v1/evaluation/metrics?organization_id=org-b", headers=_h(a)).json()
    assert r["total_failures"] == 10
    r = client.get("/api/v1/evaluation/metrics", headers={**_h(a), "X-Organization-Id": "org-b"}).json()
    assert r["total_failures"] == 10


def test_foreign_request_metrics_indistinguishable_from_unknown():
    client, _settings, a, b = _setup()
    rid_b = next(r for r in client.get("/api/v1/requests", headers=_h(b)).json())["id"]
    assert client.get(f"/api/v1/evaluation/metrics/{rid_b}", headers=_h(a)).json() is None
    assert client.get("/api/v1/evaluation/metrics/nope", headers=_h(a)).json() is None
    assert client.get(f"/api/v1/evaluation/metrics/{rid_b}", headers=_h(b)).json() is not None


def test_same_org_other_user_does_not_see_peer_aggregate():
    reset_metrics_collector()
    client, settings = _make_app()
    a = _user(client, settings, "a@test.com", "A")
    c = _user(client, settings, "c@test.com", "C")
    _seed(client, a, failures=9, duration=10)
    assert client.get("/api/v1/evaluation/metrics", headers=_h(c)).json()["count"] == 0


def test_collector_unknown_or_empty_scope_is_empty():
    reset_metrics_collector()
    c = get_metrics_collector()
    c.create("r1").failure_count = 5
    assert c.get_summary(set()) == {"count": 0}
    assert c.get_summary({"other"}) == {"count": 0}
    assert c.get_summary({"r1"})["total_failures"] == 5
