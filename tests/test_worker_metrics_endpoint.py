"""P2 hardening: worker-process Prometheus metrics must be observable.

Worker processes register event counters/histograms (worker_events_total,
job_duration_seconds, queue_jobs_*, llm_*, approval_*, ...) in their own
prometheus_client registry. The API's /metrics surface cannot see them, so
each worker exposes its registry on an HTTP endpoint
(aegisforge.worker.start_worker_metrics_server) that Prometheus scrapes per
worker (``aegisforge-workers`` job in observability/prometheus.yml).

These tests prove real runtime behavior through the configured scrape surface,
not metric-object existence:

- a worker that actually EXECUTES jobs serves counters with real values from
  its HTTP scrape endpoint (the exact surface Prometheus scrapes);
- two independent worker processes each expose their own registry, so worker
  metrics are per-process observable and attributable;
- a restarted worker starts a fresh registry (no carry-over) and its dead
  predecessor's endpoint disappears with the process;
- two workers draining one shared Redis queue produce observable completion
  metrics on both scrape surfaces (requires a real Redis; skipped otherwise);
- the metrics exposition carries only bounded labels (no request/user ids);
- the declared Prometheus scrape job and Docker Compose wiring target BOTH
  workers on the worker metrics port.
"""
from __future__ import annotations

import contextlib
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _PROJECT_ROOT / "src"

# ---------------------------------------------------------------------------
# Real child "worker" processes: each gets its own interpreter, its own
# prometheus_client default registry, and its own HTTP endpoint — the same
# process-isolation semantics as the worker-1 / worker-2 containers.
# ---------------------------------------------------------------------------

_CHILD_SCRIPT = r"""
import argparse
import os
import time

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--jobs", type=int, default=1)
parser.add_argument("--portfile", required=True)
parser.add_argument("--mode", default="memory")
parser.add_argument("--redis-url", default="")
parser.add_argument("--queue-name", default="")
parser.add_argument("--worker-id", default="child-worker")
args = parser.parse_args()

from aegisforge.async_execution.jobs import InMemoryJobQueue, JobManager, JobWorker
from aegisforge.config import Settings
from aegisforge.worker import start_worker_metrics_server

bound = start_worker_metrics_server(
    Settings(worker_metrics_port=args.port, environment="test")
)
assert bound is not None, "worker metrics server did not start"
with open(args.portfile, "w", encoding="ascii") as f:
    f.write(str(bound))


def handler(job):
    time.sleep(0.01)
    return {"ok": True}


if args.mode == "redis":
    import redis as redis_lib

    from aegisforge.async_execution.jobs import RedisJobQueue

    client = redis_lib.from_url(args.redis_url, decode_responses=True)
    queue = RedisJobQueue(client, queue_name=args.queue_name)
    manager = JobManager(queue)
else:
    queue = InMemoryJobQueue()
    manager = JobManager(queue)
    for i in range(args.jobs):
        manager.submit_job(
            request_id="req-%d" % i, workflow_id="wf-1", organization_id="org-test"
        )

worker = JobWorker(manager, handler, worker_id=args.worker_id)

# Wait for the parent's "go" signal so concurrent children start polling
# the shared queue at the same time (fair two-worker distribution).
go_path = args.portfile + ".go"
deadline = time.time() + 60
while not os.path.exists(go_path) and time.time() < deadline:
    time.sleep(0.05)

processed = 0
loop_deadline = time.time() + 60
while time.time() < loop_deadline:
    job = worker.process_next_job()
    if job is None:
        break
    processed += 1

with open(args.portfile + ".done", "w", encoding="ascii") as f:
    f.write(str(processed))

# Stay alive so the parent can scrape the endpoint, then be terminated.
while True:
    time.sleep(0.2)
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _scrape(port: int) -> str:
    """Fetch the Prometheus exposition text from a worker metrics endpoint."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
        return resp.read().decode("utf-8")


def _wait_for_file(path: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return
        time.sleep(0.05)
    raise TimeoutError(f"{path} never appeared")


def _wait_until(
    scrape: Callable[[], str], predicate: Callable[[str], bool], timeout: float = 30.0
) -> str:
    deadline = time.monotonic() + timeout
    last: str = ""
    while time.monotonic() < deadline:
        try:
            last = scrape()
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.1)
            continue
        if predicate(last):
            return last
        time.sleep(0.1)
    raise TimeoutError("condition not met on scrape endpoint; last text:\n" + last[-2000:])


def _metric_value(metrics_text: str, name: str, labels: dict[str, str]) -> float:
    """Parse a metric value from the exposition format for exact labels."""
    escaped = re.escape(name)
    if labels:
        label_str = ",".join(
            f'{k}="{re.escape(v)}"' for k, v in sorted(labels.items())
        )
        pattern = rf"^{escaped}\{{{label_str}\}} (\S+)"
    else:
        pattern = rf"^{escaped} (\S+)"
    for line in metrics_text.splitlines():
        m = re.match(pattern, line)
        if m:
            return float(m.group(1))
    return 0.0


def _spawn_worker(
    tmpdir: Path,
    *,
    jobs: int = 1,
    mode: str = "memory",
    redis_url: str = "",
    queue_name: str = "",
    worker_id: str = "child-worker",
) -> tuple[subprocess.Popen[bytes], Path]:
    """Start a real child worker process; returns (proc, portfile path)."""
    port = _free_port()
    portfile = tmpdir / f"port-{worker_id}-{port}.txt"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CHILD_SCRIPT,
            "--port",
            str(port),
            "--jobs",
            str(jobs),
            "--portfile",
            str(portfile),
            "--mode",
            mode,
            "--redis-url",
            redis_url,
            "--queue-name",
            queue_name,
            "--worker-id",
            worker_id,
        ],
        env=env,
        cwd=str(_PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return proc, portfile


def _read_bound_port(portfile: Path) -> int:
    with open(portfile, encoding="ascii") as f:
        return int(f.read().strip())


def _wait_ready(proc: subprocess.Popen[bytes], portfile: Path, timeout: float = 60.0) -> int:
    """Wait until the child signals its bound port, releasing 'go' for jobs."""
    deadline = time.monotonic() + timeout
    port: int | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None and not portfile.exists():
            _child_died(proc)
        try:
            port = _read_bound_port(portfile)
            break
        except (FileNotFoundError, ValueError):
            time.sleep(0.05)
    if port is None:
        _child_died(proc)
        raise TimeoutError(f"{portfile} never contained a bound port")
    Path(str(portfile) + ".go").write_text("go", encoding="ascii")
    return port


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    # Drain pipes so the terminated child does not leak resources.
    with contextlib.suppress(Exception):
        proc.communicate(timeout=5)


def _child_died(proc: subprocess.Popen[bytes]) -> None:
    """Raise with child output when it exited before signaling readiness."""
    try:
        _out, err = proc.communicate(timeout=10)
    except Exception:
        err = b""
    detail = err.decode("utf-8", errors="replace") if err else ""
    raise AssertionError(
        f"child worker process exited early (code={proc.returncode}):\n{detail}"
    )


def _redis_url() -> str:
    return os.environ.get("AEGISFORGE_TEST_REDIS_URL", "redis://localhost:6379/0")


def _redis_available() -> bool:
    try:
        import redis as _redis

        c = _redis.from_url(_redis_url(), decode_responses=True)
        c.ping()
        c.close()
        return True
    except Exception:
        return False


requires_redis = pytest.mark.skipif(
    not _redis_available(),
    reason="Two-worker shared-queue metrics test requires a real Redis instance",
)


# ---------------------------------------------------------------------------
# Worker metrics server behavior (fail-safe)
# ---------------------------------------------------------------------------


def test_metrics_endpoint_disabled_returns_none() -> None:
    """WORKER_METRICS_PORT=0 must disable the endpoint without raising."""
    from aegisforge.config import Settings
    from aegisforge.worker import start_worker_metrics_server

    assert (
        start_worker_metrics_server(
            Settings(worker_metrics_port=0, environment="test")
        )
        is None
    )


def test_metrics_endpoint_port_conflict_is_non_fatal() -> None:
    """If the port is taken, the worker must still start (return None, no raise).

    Observability must never break execution: a bound socket must cause a
    logged warning and a None return, not an exception.
    """
    from aegisforge.config import Settings
    from aegisforge.worker import start_worker_metrics_server

    with socket.socket() as blocker:
        blocker.bind(("0.0.0.0", 0))
        blocker.listen(1)
        taken_port = int(blocker.getsockname()[1])
        assert (
            start_worker_metrics_server(
                Settings(worker_metrics_port=taken_port, environment="test")
            )
            is None
        )


# ---------------------------------------------------------------------------
# Single worker: executing a job produces observable metrics
# ---------------------------------------------------------------------------


def test_single_worker_executes_jobs_and_exposes_metrics(tmp_path: Path) -> None:
    """A worker that EXECUTES jobs serves real counted metrics on its endpoint."""
    proc, portfile = _spawn_worker(tmp_path, jobs=3, worker_id="w-solo")
    try:
        port = _wait_ready(proc, portfile)
        _wait_for_file(str(portfile) + ".done", timeout=60)

        text = _wait_until(
            lambda: _scrape(port),
            lambda t: _metric_value(t, "worker_events_total", {"status": "completed"})
            >= 3,
        )
        # Executed work is observable with real counts (not registration-only).
        assert _metric_value(text, "worker_events_total", {"status": "completed"}) == 3
        assert (
            _metric_value(text, "job_duration_seconds_count", {"status": "completed"})
            == 3
        )
        assert _metric_value(text, "queue_jobs_total", {"status": "completed"}) == 3
        # A well-formed Prometheus exposition the scrape target can parse.
        assert "# HELP worker_events_total" in text
        assert "# TYPE worker_events_total counter" in text
    finally:
        _terminate(proc)


# ---------------------------------------------------------------------------
# Two workers: each process exposes its own registry (per-worker attribution)
# ---------------------------------------------------------------------------


def test_two_workers_expose_independent_metrics(tmp_path: Path) -> None:
    """worker-1 and worker-2 each expose their own registry values.

    Two distinct processes executing different amounts of work must show
    their own counts on their own scrape endpoints — proving per-worker
    observability and that registries are not shared.
    """
    proc1, portfile1 = _spawn_worker(tmp_path, jobs=2, worker_id="w-one")
    proc2, portfile2 = _spawn_worker(tmp_path, jobs=3, worker_id="w-two")
    try:
        port1 = _wait_ready(proc1, portfile1)
        port2 = _wait_ready(proc2, portfile2)
        _wait_for_file(str(portfile1) + ".done", timeout=60)
        _wait_for_file(str(portfile2) + ".done", timeout=60)

        text1 = _wait_until(
            lambda: _scrape(port1),
            lambda t: _metric_value(t, "worker_events_total", {"status": "completed"})
            == 2,
        )
        text2 = _wait_until(
            lambda: _scrape(port2),
            lambda t: _metric_value(t, "worker_events_total", {"status": "completed"})
            == 3,
        )

        assert _metric_value(text1, "worker_events_total", {"status": "completed"}) == 2
        assert _metric_value(text2, "worker_events_total", {"status": "completed"}) == 3
        assert (
            _metric_value(text1, "job_duration_seconds_count", {"status": "completed"})
            == 2
        )
        assert (
            _metric_value(text2, "job_duration_seconds_count", {"status": "completed"})
            == 3
        )
        # Independent registries: worker-1 does not see worker-2's counts.
        assert port1 != port2
    finally:
        _terminate(proc1)
        _terminate(proc2)


# ---------------------------------------------------------------------------
# Restart semantics: fresh registry, dead endpoint disappears
# ---------------------------------------------------------------------------


def test_worker_restart_starts_fresh_registry(tmp_path: Path) -> None:
    """A replaced worker starts at zero and its predecessor's endpoint is gone."""
    first, portfile1 = _spawn_worker(tmp_path, jobs=2, worker_id="w-gen1")
    port1 = _wait_ready(first, portfile1)
    try:
        _wait_for_file(str(portfile1) + ".done", timeout=60)
        text1 = _wait_until(
            lambda: _scrape(port1),
            lambda t: _metric_value(t, "worker_events_total", {"status": "completed"})
            == 2,
        )
        assert _metric_value(text1, "worker_events_total", {"status": "completed"}) == 2
    finally:
        _terminate(first)

    # The dead process's endpoint no longer answers (no stale scrape target).
    with pytest.raises((urllib.error.URLError, ConnectionError, OSError)):
        urllib.request.urlopen(f"http://127.0.0.1:{port1}/", timeout=3)

    # A replacement process starts from a fresh registry: 1 new job, not 3.
    second, portfile2 = _spawn_worker(tmp_path, jobs=1, worker_id="w-gen2")
    try:
        port2 = _wait_ready(second, portfile2)
        _wait_for_file(str(portfile2) + ".done", timeout=60)
        text2 = _wait_until(
            lambda: _scrape(port2),
            lambda t: _metric_value(t, "worker_events_total", {"status": "completed"})
            >= 1,
        )
        assert _metric_value(text2, "worker_events_total", {"status": "completed"}) == 1
    finally:
        _terminate(second)


# ---------------------------------------------------------------------------
# Concurrency: two workers draining one shared queue (real Redis)
# ---------------------------------------------------------------------------


@requires_redis
def test_two_workers_shared_queue_metrics(tmp_path: Path) -> None:
    """Two workers draining one Redis queue produce observable completion metrics."""
    import redis as redis_lib

    from aegisforge.async_execution.jobs import JobManager, RedisJobQueue

    queue_name = f"aegisforge:test:metrics:{int(time.time() * 1000)}"
    client = redis_lib.from_url(_redis_url(), decode_responses=True)
    try:
        client.delete(queue_name)
        manager = JobManager(RedisJobQueue(client, queue_name=queue_name))
        total = 8
        job_ids = [
            manager.submit_job(
                request_id=f"req-{i}", workflow_id="wf-shared", organization_id="org-test"
            ).job_id
            for i in range(total)
        ]

        proc1, portfile1 = _spawn_worker(
            tmp_path, mode="redis", redis_url=_redis_url(), queue_name=queue_name,
            worker_id="redis-w1",
        )
        proc2, portfile2 = _spawn_worker(
            tmp_path, mode="redis", redis_url=_redis_url(), queue_name=queue_name,
            worker_id="redis-w2",
        )
        try:
            port1 = _wait_ready(proc1, portfile1)
            port2 = _wait_ready(proc2, portfile2)
            _wait_for_file(str(portfile1) + ".done", timeout=60)
            _wait_for_file(str(portfile2) + ".done", timeout=60)

            def completed_sum() -> float:
                return _metric_value(
                    _scrape(port1), "worker_events_total", {"status": "completed"}
                ) + _metric_value(
                    _scrape(port2), "worker_events_total", {"status": "completed"}
                )

            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and completed_sum() < total:
                time.sleep(0.2)

            text1 = _scrape(port1)
            text2 = _scrape(port2)
            done1 = _metric_value(text1, "worker_events_total", {"status": "completed"})
            done2 = _metric_value(text2, "worker_events_total", {"status": "completed"})
            # No lost observations under concurrency: every job is counted
            # exactly once across the two scrape surfaces.
            assert done1 + done2 == total
            # Both workers are actually observable through their own endpoint.
            assert _metric_value(
                text1, "queue_jobs_total", {"status": "completed"}
            ) + _metric_value(text2, "queue_jobs_total", {"status": "completed"}) == total
            # Claiming is recorded on the Redis queue path (production queue).
            assert _metric_value(
                text1, "worker_events_total", {"status": "claimed"}
            ) + _metric_value(text2, "worker_events_total", {"status": "claimed"}) == total
            # The Phase 6C claim counter must move on the atomic pop+claim
            # path too (regression: it used to stay 0 because only the
            # legacy claim_job() path incremented it).
            assert (
                _metric_value(text1, "queue_jobs_claimed_total", {})
                + _metric_value(text2, "queue_jobs_claimed_total", {})
                == total
            )
        finally:
            _terminate(proc1)
            _terminate(proc2)
    finally:
        client.delete(queue_name)
        for jid in locals().get("job_ids", []):
            client.delete(f"aegisforge:job:{jid}")
        client.close()


# ---------------------------------------------------------------------------
# Label hygiene: no high-cardinality / private data in the exposition
# ---------------------------------------------------------------------------


def test_worker_metrics_have_no_high_cardinality_labels(tmp_path: Path) -> None:
    """The worker exposition must not leak request ids, users, or prompts."""
    proc, portfile = _spawn_worker(tmp_path, jobs=2, worker_id="w-labels")
    try:
        port = _wait_ready(proc, portfile)
        _wait_for_file(str(portfile) + ".done", timeout=60)
        text = _wait_until(
            lambda: _scrape(port),
            lambda t: _metric_value(t, "worker_events_total", {"status": "completed"})
            >= 2,
        )
        for forbidden in ("request_id=", "user_id=", "owner_id=", "prompt=", "trace_id="):
            assert forbidden not in text, f"high-cardinality label leaked: {forbidden}"
        # worker_events_total carries only the bounded status label.
        assert 'worker_events_total{status="completed"}' in text
    finally:
        _terminate(proc)


# ---------------------------------------------------------------------------
# Configuration wiring: Prometheus scrape job + Compose expose BOTH workers
# ---------------------------------------------------------------------------


def test_prometheus_scrape_config_targets_both_workers() -> None:
    """The configured scrape surface targets worker-1 and worker-2 metrics."""
    import yaml

    config = yaml.safe_load(
        (_PROJECT_ROOT / "observability" / "prometheus.yml").read_text(encoding="utf-8")
    )
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    assert "aegisforge-workers" in jobs
    targets = jobs["aegisforge-workers"]["static_configs"][0]["targets"]
    assert "worker-1:9100" in targets
    assert "worker-2:9100" in targets


def test_compose_wires_worker_metrics_port_for_both_workers() -> None:
    """Docker Compose passes WORKER_METRICS_PORT to both worker services."""
    import yaml

    compose = yaml.safe_load(
        (_PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    for service in ("worker-1", "worker-2"):
        env = compose["services"][service]["environment"]
        assert "WORKER_METRICS_PORT" in env
        # Internal only: the metrics port must never be published to the host.
        assert "9100:9100" not in (compose["services"][service].get("ports") or [])


# ---------------------------------------------------------------------------
# Existing API metrics surface remains correct
# ---------------------------------------------------------------------------


def test_api_metrics_surface_still_serves() -> None:
    """The API /metrics endpoint keeps working alongside worker endpoints."""
    from fastapi.testclient import TestClient

    from aegisforge.app import create_app
    from aegisforge.config import Settings

    settings = Settings(
        database_url="sqlite:///:memory:",
        secret_key="test-secret",
        environment="test",
    )
    client = TestClient(create_app(settings=settings))
    resp = client.get("/metrics")
    assert resp.status_code == 200
    body = resp.text
    # Process-independent gauges the API owns remain exposed for alerts.
    assert "active_workers" in body
    assert "queue_depth" in body
