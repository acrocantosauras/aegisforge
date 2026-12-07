"""End-to-end trace verification against a running stack with Jaeger.

    python scripts/trace_e2e_check.py [--api http://127.0.0.1:8000] [--jaeger http://127.0.0.1:16686]

Sends one request with a known W3C traceparent through the real API -> Redis queue ->
worker -> workflow -> agents -> tools/retrieval -> database path, waits for the
workflow to finish, then reads the trace back from Jaeger's query API and checks:
  * spans from BOTH services (aegisforge-api and aegisforge-worker) share the trace id
  * the expected span kinds are present (HTTP server, worker.job, workflow.node,
    agent.execute, tool.execute, rag.retrieve, db.*)
  * no tag value contains the bearer token, the password, the request intent or
    other sensitive markers
Development stack only: registers a throwaway user with a random password.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import time

import httpx

MARKER = "TRACE-CANARY-" + secrets.token_hex(4)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--jaeger", default="http://127.0.0.1:16686")
    ap.add_argument("--output")
    a = ap.parse_args()

    email = f"trace-{secrets.token_hex(4)}@example.com"
    password = "Trace-" + secrets.token_urlsafe(12)
    trace_id = secrets.token_hex(16)
    parent = f"00-{trace_id}-{secrets.token_hex(8)}-01"
    intent = f"Conduct enterprise knowledge research on data access policy {MARKER}"
    with httpx.Client(timeout=30) as c:
        r = c.post(f"{a.api}/api/v1/auth/register", json={"email": email, "password": password, "full_name": "Trace"})
        r.raise_for_status()
        token = c.post(f"{a.api}/api/v1/auth/login", json={"email": email, "password": password}).json()["access_token"]
        h = {"Authorization": f"Bearer {token}", "traceparent": parent}
        rid = c.post(f"{a.api}/api/v1/requests", json={"intent": intent}, headers=h).json()["id"]
        sub = c.post(f"{a.api}/api/v1/execution/requests/{rid}/execute-async", headers=h)
        print("execute-async:", sub.status_code)
        status = ""
        for _ in range(120):
            status = c.get(f"{a.api}/api/v1/requests/{rid}", headers={"Authorization": f"Bearer {token}"}).json()["status"]
            if status in ("completed", "failed", "cancelled"):
                break
            time.sleep(1)
        print("workflow status:", status)

        trace: dict = {}
        last, stable = -1, 0
        for _ in range(60):  # spans are batched and exported asynchronously by two services
            time.sleep(3)
            q = c.get(f"{a.jaeger}/api/traces/{trace_id}")
            if q.status_code == 200 and q.json().get("data"):
                trace = q.json()["data"][0]
                services = {p["serviceName"] for p in trace["processes"].values()}
                ops = {s["operationName"] for s in trace["spans"]}
                n = len(trace["spans"])
                stable = stable + 1 if n == last else 0
                last = n
                # done when both services reported, the worker root closed, and the count settled
                if {"aegisforge-api", "aegisforge-worker"} <= services and "worker.job" in ops and stable >= 3:
                    break
    if not trace:
        print("FAIL: trace not found in Jaeger")
        return 1
    procs = trace["processes"]
    spans = trace["spans"]
    services = sorted({procs[s["processID"]]["serviceName"] for s in spans})
    names = sorted({s["operationName"] for s in spans})
    by_service: dict[str, int] = {}
    for s in spans:
        by_service[procs[s["processID"]]["serviceName"]] = by_service.get(procs[s["processID"]]["serviceName"], 0) + 1
    tag_blob = json.dumps([s.get("tags", []) for s in spans] + [s.get("logs", []) for s in spans])
    leaks = [x for x in (token, password, MARKER, "Bearer", "data access policy", email) if x in tag_blob]
    wanted = {
        "http_server": any(n.startswith(("POST /api/v1/", "GET /api/v1/")) for n in names),
        "worker.job": "worker.job" in names,
        "workflow.node": any(n.startswith("workflow.node ") for n in names),
        "agent.execute": "agent.execute" in names,
        "tool.execute": "tool.execute" in names,
        "rag.retrieve": "rag.retrieve" in names,
        "db": any(n.startswith("db.") for n in names),
    }
    roots = [s for s in spans if not s.get("references")]
    report = {"trace_id": trace_id, "services": services, "spans": len(spans), "spans_by_service": by_service,
              "operation_names": names, "checks": wanted, "sensitive_values_found": leaks,
              "spans_without_parent_in_trace": len(roots), "workflow_status": status}
    print(json.dumps(report, indent=2))
    if a.output:
        with open(a.output, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    ok = all(wanted.values()) and not leaks and {"aegisforge-api", "aegisforge-worker"} <= set(services)
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
