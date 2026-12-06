"""Repeatable bounded load test with warm-up, repeated runs and variability.

    python scripts/load_test_v2.py --api http://127.0.0.1:8000 --levels 2,4,8 --repeats 3 \
        --warmup 2 --deadline 120 --provider-label deterministic --output out.json

For each concurrency level and each repeat it measures:
  * workflow journey: POST /requests -> POST execute-async -> poll to terminal
      - submit latency (the two POSTs), end-to-end latency (p50/p95/p99), failure rate
  * read path: GET /requests/{id} and GET /requests (list) latency (p50/p95/p99)
  * throughput (completed workflows / wall second)
  * container CPU/memory samples via `docker stats` (peak per container)
  * queue wait proxy: end-to-end minus the shortest observed end-to-end in the level
Then, across the repeats: mean, stdev and coefficient of variation per metric.

Honesty rules baked in:
  * `--provider-label` is recorded in the output. With deterministic providers the
    numbers say NOTHING about real-LLM latency, tokens or cost.
  * Users are created and logged in BEFORE timing starts (bcrypt cost is excluded
    from workflow latency and reported separately).
  * Bounded: hard per-workflow deadline, bounded polling, max concurrency capped at 32,
    and a level is aborted if /health fails.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx

TERMINAL = {"completed", "failed", "cancelled"}
INTENT = "Conduct enterprise knowledge research on the data access policy and summarize it with citations"
MAX_CONCURRENCY = 32


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, max(0, round(p / 100 * (len(ordered) - 1))))], 4)


def dist(values: list[float]) -> dict:
    return {"n": len(values), "p50": pct(values, 50), "p95": pct(values, 95), "p99": pct(values, 99),
            "max": round(max(values), 4) if values else 0.0}


class Sampler(threading.Thread):
    """Samples `docker stats` for the duration of a run; records the peak per container."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.stop_flag = threading.Event()
        self.peaks: dict[str, dict[str, float]] = {}

    def run(self) -> None:
        while not self.stop_flag.is_set():
            try:
                out = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}"],
                    capture_output=True, text=True, timeout=20, check=False,
                ).stdout
            except Exception:
                return
            for line in out.strip().splitlines():
                try:
                    name, cpu, mem = line.split("|")
                    cpu_v = float(cpu.strip("%"))
                    mem_v = float(mem.split("/")[0].strip().replace("MiB", "").replace("GiB", "000").replace("KiB", "0"))
                except ValueError:
                    continue
                peak = self.peaks.setdefault(name, {"cpu_pct": 0.0, "mem_mib": 0.0})
                peak["cpu_pct"] = max(peak["cpu_pct"], cpu_v)
                peak["mem_mib"] = max(peak["mem_mib"], mem_v)
            self.stop_flag.wait(1.0)


def make_user(client: httpx.Client, api: str) -> tuple[dict, float]:
    email = f"lt-{uuid.uuid4().hex[:10]}@example.com"
    pw = "LoadTest-" + uuid.uuid4().hex[:10]
    t0 = time.monotonic()
    r = client.post(f"{api}/api/v1/auth/register", json={"email": email, "password": pw, "full_name": "LT"})
    r.raise_for_status()
    tok = client.post(f"{api}/api/v1/auth/login", json={"email": email, "password": pw}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}, time.monotonic() - t0


def one_workflow(api: str, headers: dict, deadline: float, poll: float = 0.5) -> dict:
    res: dict = {"ok": False, "status": "", "submit_s": 0.0, "e2e_s": 0.0, "reads": [], "error": ""}
    with httpx.Client(timeout=30) as c:
        try:
            t0 = time.monotonic()
            rid = c.post(f"{api}/api/v1/requests", json={"intent": INTENT}, headers=headers).json()["id"]
            sub = c.post(f"{api}/api/v1/execution/requests/{rid}/execute-async", headers=headers)
            res["submit_s"] = time.monotonic() - t0
            if sub.status_code not in (200, 202):
                res["error"] = f"submit {sub.status_code}"
                return res
            while time.monotonic() - t0 < deadline:
                r0 = time.monotonic()
                st = c.get(f"{api}/api/v1/requests/{rid}", headers=headers).json().get("status", "")
                res["reads"].append(time.monotonic() - r0)
                if st in TERMINAL:
                    res["status"], res["e2e_s"], res["ok"] = st, time.monotonic() - t0, st == "completed"
                    break
                time.sleep(poll)
            else:
                res["error"] = "deadline"
            l0 = time.monotonic()
            c.get(f"{api}/api/v1/requests", headers=headers)
            res["reads"].append(time.monotonic() - l0)
        except Exception as exc:
            res["error"] = type(exc).__name__
    return res


def run_level(api: str, concurrency: int, deadline: float, users: list[dict]) -> dict:
    sampler = Sampler()
    sampler.start()
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda h: one_workflow(api, h, deadline), users[:concurrency]))
    wall = time.monotonic() - t0
    sampler.stop_flag.set()
    sampler.join(timeout=5)
    ok = [r for r in results if r["ok"]]
    e2e = [r["e2e_s"] for r in ok]
    floor = min(e2e) if e2e else 0.0
    reads = [x for r in results for x in r["reads"]]
    return {
        "concurrency": concurrency, "workflows": len(results), "completed": len(ok),
        "error_rate": round(1 - len(ok) / max(1, len(results)), 4),
        "errors": sorted({r["error"] or r["status"] for r in results if not r["ok"]}),
        "wall_s": round(wall, 3), "throughput_wf_per_s": round(len(ok) / wall, 4) if wall else 0.0,
        "submit_latency_s": dist([r["submit_s"] for r in results]),
        "e2e_latency_s": dist(e2e),
        "queue_wait_proxy_s": dist([max(0.0, x - floor) for x in e2e]),
        "read_latency_s": dist(reads),
        "peak_resources": {k: v for k, v in sampler.peaks.items() if any(t in k for t in ("api", "worker", "postgres", "redis"))},
    }


def variability(runs: list[dict], key: str) -> dict:
    vals = [r[key] if not isinstance(r[key], dict) else r[key]["p95"] for r in runs]
    mean = statistics.fmean(vals) if vals else 0.0
    sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
    return {"values": vals, "mean": round(mean, 4), "stdev": round(sd, 4), "cv": round(sd / mean, 4) if mean else 0.0}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--levels", default="2,4,8")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--warmup", type=int, default=2, help="warm-up workflows (not measured)")
    ap.add_argument("--deadline", type=float, default=120.0)
    ap.add_argument("--provider-label", default="unspecified", help="e.g. deterministic | <model name>")
    ap.add_argument("--output", required=True)
    args = ap.parse_args()
    levels = [min(int(x), MAX_CONCURRENCY) for x in args.levels.split(",") if x]

    report: dict = {"started_utc": datetime.now(UTC).isoformat(), "api": args.api, "provider_label": args.provider_label,
                    "levels": levels, "repeats": args.repeats, "warmup": args.warmup, "results": []}
    with httpx.Client(timeout=30) as c:
        if c.get(f"{args.api}/api/v1/health").status_code != 200:
            print("API not healthy; aborting", file=sys.stderr)
            return 3
        report["ready"] = c.get(f"{args.api}/api/v1/ready").json()
        t0 = time.monotonic()
        need = sum(levels) * args.repeats + args.warmup  # every run gets its own fresh users
        users, auth_costs = [], []
        for _ in range(need):
            h, cost = make_user(c, args.api)
            users.append(h)
            auth_costs.append(cost)
        report["setup"] = {"users": len(users), "register_login_s": dist(auth_costs), "setup_wall_s": round(time.monotonic() - t0, 2)}

    # warm-up: not measured
    if args.warmup:
        with ThreadPoolExecutor(max_workers=args.warmup) as pool:
            list(pool.map(lambda h: one_workflow(args.api, h, args.deadline), users[: args.warmup]))
    cursor = args.warmup
    for level in levels:
        runs = []
        for rep in range(args.repeats):
            batch = users[cursor: cursor + level]
            cursor += level
            if len(batch) < level:
                raise RuntimeError(f"internal error: {len(batch)} users available for concurrency {level}")
            if httpx.get(f"{args.api}/api/v1/health", timeout=10).status_code != 200:
                print("health check failed; stopping", file=sys.stderr)
                break
            run = run_level(args.api, level, args.deadline, batch)
            run["repeat"] = rep + 1
            runs.append(run)
            print(f"c={level} rep={rep + 1}: {run['completed']}/{run['workflows']} ok, e2e p50={run['e2e_latency_s']['p50']}s "
                  f"p95={run['e2e_latency_s']['p95']}s p99={run['e2e_latency_s']['p99']}s, {run['throughput_wf_per_s']} wf/s")
        report["results"].append({
            "concurrency": level, "runs": runs,
            "variability": {
                "e2e_p95_s": variability([{**r, "e2e": r["e2e_latency_s"]} for r in runs], "e2e"),
                "throughput_wf_per_s": variability(runs, "throughput_wf_per_s"),
                "error_rate": variability(runs, "error_rate"),
            } if runs else {},
        })
    report["finished_utc"] = datetime.now(UTC).isoformat()
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    print("report:", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
