"""Failure test with SIMULATED providers: break the main provider and measure what an app sees.

    python -m bench.run_bench            # about 23 minutes, no API key, free
    python -m bench.run_bench --quick    # 20 requests per case, to check that it runs

Part 1 runs the full gateway through six situations at three levels of load. Part 2 compares it
with setups that lack a safety feature, at 10 requests at a time. The gateway runs as a real
process and is called over HTTP. Needs Redis (docker compose up -d redis).

"Completed" means the app got an HTTP 200 answer. It says nothing about whether it was correct.
Results go to bench/results/simulated.json (every number) and simulated.md (the tables).
"""
import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx2 as httpx
import redis.asyncio as redis
import yaml

from gateway.store import Store

FAKE, FAKE_BACKUP, GATEWAY = "http://127.0.0.1:9100", "http://127.0.0.1:9102", "http://127.0.0.1:9101"
# Database 15, so a simulated outage never opens the circuits of a gateway you are really using.
REDIS_URL = os.getenv("BENCH_REDIS_URL", "redis://127.0.0.1:6379/15")
LEVELS = [1, 10, 25]  # requests at a time
TIMEOUT_S = 2.0   # shorter than the 15 s in gateway.yaml, so the timeout case finishes in minutes
COOLDOWN_S = 5.0  # shorter than the 30 s in gateway.yaml, for the same reason
OFF = {"window": 1_000_000, "min_calls": 1_000_000, "max_timeouts": 1_000_000}  # never enough calls to judge: circuit breaker off

FULL = "Full gateway"
SETUPS = {  # name: (route, attempts per target, changes to the circuit breaker)
    "No protection": ("claude-only", 1, OFF),
    "Retry": ("claude-only", 2, OFF),
    "Retry + fallback": ("default", 2, OFF),
    FULL: ("default", 2, {}),
}
SCENARIOS = {  # mode of the fake provider: label
    "healthy": "Normal operation",
    "flaky": "30% transient failures (529)",
    "outage": "Full outage (can't connect)",
    "hang": "Provider timeout (no reply)",
    "rate_limited": "HTTP 429 (retry-after 20 s)",
    "server_error": "HTTP 500",
}


def write_config(folder: str, attempts: int, breaker: dict) -> str:
    config = yaml.safe_load(Path("gateway.yaml").read_text(encoding="utf-8"))
    config["targets"]["claude-haiku"]["timeout_s"] = TIMEOUT_S
    config["routes"]["default"] = ["claude-haiku", "local-qwen"]  # only these two are simulated
    config["retry"]["max_attempts"] = attempts
    config["breaker"] |= {"cooldown_s": COOLDOWN_S} | breaker
    path = Path(folder) / "gateway.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(path)


def start_fake(url: str, logfile, forward: bool = False) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "uvicorn", "bench.fake_providers:app", "--port", url.rsplit(":")[-1],
                             "--log-level", "warning"], env=os.environ | {"CLAUDE_FORWARD": str(int(forward)), "WEB_CONCURRENCY": "1"},
                            stdout=logfile, stderr=logfile)


def start_gateway(env: dict, logfile, workers: int = 1) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "gateway.serve", "--port", GATEWAY.rsplit(":")[-1],
                             "--log-level", "warning"], stdout=logfile, stderr=logfile,
                            env=os.environ | {"REDIS_URL": REDIS_URL, "WEB_CONCURRENCY": str(workers),
                                              "NO_PROXY": "127.0.0.1"} | env)


def stop(process: subprocess.Popen):
    process.terminate()
    process.wait()


async def wait_until_up(client: httpx.AsyncClient, url: str):
    for _ in range(100):
        try:
            await client.get(url)
            return
        except httpx.TransportError:
            await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} did not start")


async def forget_circuits():
    """Circuits live in Redis, so without this one case would start with the state of the last."""
    async with redis.Redis.from_url(REDIS_URL) as r:
        for key in [k async for k in r.scan_iter("breaker:*")]:
            await r.delete(key)


async def ask(client: httpx.AsyncClient, key: str, route: str) -> dict:
    started = time.perf_counter()
    r = await client.post(f"{GATEWAY}/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                          json={"model": route, "messages": [{"role": "user", "content": "ping"}]})
    ms = (time.perf_counter() - started) * 1000
    if r.status_code not in (200, 503):
        raise RuntimeError(f"unexpected {r.status_code}: {r.text}")
    ok = r.status_code == 200
    return {"ok": ok, "ms": ms, "fallback": ok and r.json()["gateway"]["used_fallback"]}


async def run_load(client, key, route, n, concurrency) -> list[dict]:
    queue = iter(range(n))
    results = []

    async def worker():
        for _ in queue:
            results.append(await ask(client, key, route))
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return results


def percentiles(values: list[float]) -> dict:
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50_ms": round(cuts[49]), "p95_ms": round(cuts[94]), "p99_ms": round(cuts[98])}


def work_per_request(store: Store, app: str) -> dict:
    """Calls, retries and fallbacks, from the gateway's own log of attempts."""
    rows = store.query("SELECT request_id, target, outcome FROM attempts JOIN requests USING (request_id) "
                       "WHERE app = ?", (app,))
    requests = store.query("SELECT COUNT(*) AS n FROM requests WHERE app = ?", (app,))[0]["n"]
    calls = [(r["request_id"], r["target"]) for r in rows if r["outcome"] != "skipped_open_circuit"]
    visited = {(r["request_id"], r["target"]) for r in rows}
    return {"claude_calls": sum(target == "claude-haiku" for _, target in calls),
            "timed_out_calls": sum(r["outcome"] == "timeout" for r in rows),
            "provider_calls_per_request": round(len(calls) / requests, 3),
            "retries_per_request": round((len(calls) - len(set(calls))) / requests, 3),
            "fallbacks_per_request": round((len(visited) - len({r for r, _ in visited})) / requests, 3)}


class Bench:
    def __init__(self, client, folder, logfile, n):
        self.client, self.folder, self.logfile, self.n = client, folder, logfile, n
        self.store = Store(str(Path(folder) / "bench.db"))
        self.redis = redis.Redis.from_url(REDIS_URL, decode_responses=True)
        self.fake = None

    def new_key(self, name):
        return self.store.create_app(name, 1_000_000, 1000)

    async def start_provider(self):
        self.fake = start_fake(FAKE, self.logfile)
        await wait_until_up(self.client, f"{FAKE}/docs")

    async def break_provider(self, scenario):
        if scenario == "outage":
            await asyncio.to_thread(stop, self.fake)  # nothing listens any more: connection refused
        else:
            await self.client.post(f"{FAKE}/control/{scenario}")

    async def repair_provider(self, scenario) -> int | None:
        """Returns how many calls reached the provider, or None if it was not running."""
        if scenario == "outage":
            await self.start_provider()
            return None
        return (await self.client.post(f"{FAKE}/control/healthy")).json()["claude_calls"]

    async def wait_for_circuit(self, state) -> float:
        """Watches Redis every 2 ms. Returns the moment the circuit reached the state."""
        while await self.redis.hget("breaker:claude-haiku", "state") != state:
            await asyncio.sleep(0.002)
        return time.perf_counter()

    async def recover(self, key, concurrency, repaired) -> dict:
        """Keeps the load going after the provider is back, until the circuit closes."""
        closed = asyncio.create_task(self.wait_for_circuit("closed"))
        results = []

        async def worker():
            while not closed.done():
                results.append(await ask(self.client, key, "default"))
        await asyncio.wait_for(asyncio.gather(*(worker() for _ in range(concurrency))), 60)
        return {"recovery_s": round(closed.result() - repaired, 2), "requests_during_recovery": len(results),
                "failed_during_recovery": sum(not r["ok"] for r in results)}

    async def case(self, setup, scenario, concurrency, settings=None, name=None) -> dict:
        """settings: used instead of SETUPS[setup]. name: tells repeated runs of one case apart."""
        route, attempts, breaker = settings or SETUPS[setup]
        await forget_circuits()
        gateway = start_gateway({
            "GATEWAY_CONFIG": write_config(self.folder, attempts, breaker), "GATEWAY_DB": self.store.path,
            "ANTHROPIC_API_KEY": "fake", "ANTHROPIC_BASE_URL": f"{FAKE}/claude",
            "OLLAMA_URL": f"{FAKE_BACKUP}/ollama"}, self.logfile)
        try:
            await wait_until_up(self.client, f"{GATEWAY}/health")
            app = name or f"{setup}/{scenario}/{concurrency}"
            key, other = self.new_key(app), self.new_key(f"{app}/not measured")
            await run_load(self.client, other, route, max(10, concurrency), concurrency)  # open the connections
            await self.break_provider(scenario)

            opened = asyncio.create_task(self.wait_for_circuit("open"))
            started = time.perf_counter()
            load = await run_load(self.client, key, route, self.n, concurrency)
            seconds = time.perf_counter() - started
            detection = round(opened.result() - started, 3) if opened.done() else None
            opened.cancel()
            still_open = await self.redis.hget("breaker:claude-haiku", "state") != "closed"
            received = await self.repair_provider(scenario)
            repaired = time.perf_counter()

            row = {"setup": setup, "scenario": scenario, "concurrency": concurrency, "requests": len(load),
                   "completed": sum(r["ok"] for r in load),
                   "completion_pct": round(100 * sum(r["ok"] for r in load) / len(load), 1),
                   "answered_by_backup": sum(r["fallback"] for r in load),
                   **percentiles([r["ms"] for r in load]),
                   "throughput_rps": round(len(load) / seconds, 1), **work_per_request(self.store, app),
                   "detection_s": detection, "recovery_s": None}
            if received is not None and received != row["claude_calls"]:
                raise RuntimeError(f"the gateway logged {row['claude_calls']} calls, the provider got {received}")
            if still_open:
                row |= await self.recover(other, concurrency, repaired)
            print(row, flush=True)
            return row | {"latencies_ms": [round(r["ms"], 1) for r in load]}
        finally:
            stop(gateway)


def markdown(report: dict) -> str:
    def seconds(value, none):
        return none if value is None else f"{value:.2f} s"

    c = report["conditions"]
    lines = [
        "# Simulated benchmark results", "",
        "**These numbers come from simulated providers, not from real models.** They measure the gateway's logic.",
        '"Completed" means the app received an HTTP 200 answer. It does not mean the answer was correct.', "",
        f"- Run {report['run_at']} on {c['machine']}, {c['requests_per_case']} requests per case",
        f"- Simulated main provider answers in {c['main_delay_ms']} ms, simulated backup in {c['backup_delay_ms']} ms",
        f"- Provider timeout {c['provider_timeout_s']:g} s, circuit opens when {c['breaker']['failure_rate']:.0%} of the last "
        f"{c['breaker']['window']} calls failed (at least {c['breaker']['min_calls']} calls) "
        f"or after {c['breaker']['max_timeouts']} timeouts without a good answer, "
        f"cooldown {c['cooldown_s']:g} s, {c['attempts_per_target']} attempts per provider, {c['workers']} gateway worker",
        "- Closed loop: each simulated user sends the next request when the last one is answered", "",
        "## Full gateway", "",
        "| Situation | At a time | Completed | p50 | p95 | p99 | Requests/s | Provider calls per request "
        "| Retries per request | Fallbacks per request | Detection | Recovery |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in report["full_gateway"]:
        label = SCENARIOS[r["scenario"]] if r["concurrency"] == LEVELS[0] else ""
        lines.append(
            f"| {label} | {r['concurrency']} | {r['completion_pct']}% ({r['completed']}/{r['requests']}) | {r['p50_ms']} ms "
            f"| {r['p95_ms']} ms | {r['p99_ms']} ms | {r['throughput_rps']} | {r['provider_calls_per_request']:.2f} "
            f"| {r['retries_per_request']:.2f} | {r['fallbacks_per_request']:.2f} "
            f"| {seconds(r['detection_s'], 'did not open')} | {seconds(r['recovery_s'], '-')} |")
    failed = sum(r.get("failed_during_recovery", 0) for r in report["full_gateway"])
    during = sum(r.get("requests_during_recovery", 0) for r in report["full_gateway"])
    lines += [
        "", f"Failed requests while the provider was recovering: {failed} of {during}.", "",
        f"## What each safety feature adds ({c['comparison_concurrency']} at a time)", "",
        "| Situation | Setup | Completed | p50 | p95 | p99 | Requests/s | Calls to the main provider |",
        "|---|---|---|---|---|---|---|---|"]
    full = [r for r in report["full_gateway"] if r["concurrency"] == c["comparison_concurrency"]]
    for scenario, label in SCENARIOS.items():
        for r in [r for r in report["comparison"] + full if r["scenario"] == scenario]:
            lines.append(f"| {label} | {r['setup']} | {r['completion_pct']}% | {r['p50_ms']} ms | {r['p95_ms']} ms "
                         f"| {r['p99_ms']} ms | {r['throughput_rps']} | {r['claude_calls']} |")
            label = ""
    lines += ["", "## Definitions", "",
              "- **Latency** (p50, p95, p99): time from sending the request to the full response, for all requests, failed ones included.",
              "- **Provider calls**: calls the gateway sent to any provider. **Retries**: second and later calls to the same provider within one request.",
              "- **Fallbacks**: times a request moved on to the next provider, including when the first was skipped because its circuit was open.",
              "- **Detection**: from the first request after the failure starts until the circuit opens.",
              "- **Recovery**: from the moment the provider works again until the circuit closes, with the load still running. Measured once per case. "
              "It depends on how much of the cooldown was left, so it varies between runs."]
    return "\n".join(lines) + "\n"


async def main(n: int):
    comparison_concurrency = 10
    out = Path("bench/results")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, \
            open(Path(folder) / "log.txt", "w") as logfile:
        backup = start_fake(FAKE_BACKUP, logfile)
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            bench = Bench(client, folder, logfile, n)
            try:
                await wait_until_up(client, f"{FAKE_BACKUP}/docs")
                await bench.start_provider()
                full = [await bench.case(FULL, s, c) for s in SCENARIOS for c in LEVELS]
                comparison = [await bench.case(setup, s, comparison_concurrency)
                              for s in SCENARIOS for setup in SETUPS if setup != FULL]
            finally:
                await bench.redis.aclose()
                stop(backup)
                if bench.fake:
                    stop(bench.fake)

    report = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "providers": "SIMULATED",
        "completed_means": "HTTP 200 received, not a correct answer",
        "conditions": {"requests_per_case": n, "provider_timeout_s": TIMEOUT_S, "cooldown_s": COOLDOWN_S,
                       "breaker": yaml.safe_load(Path("gateway.yaml").read_text(encoding="utf-8"))["breaker"] | {"cooldown_s": COOLDOWN_S}, "attempts_per_target": SETUPS[FULL][1], "workers": 1,
                       "main_delay_ms": 50, "backup_delay_ms": 150, "comparison_concurrency": comparison_concurrency,
                       "machine": f"{platform.system()}, {os.cpu_count()} CPUs, Python {platform.python_version()}"},
        "full_gateway": full, "comparison": comparison}
    if n < 100:
        out = Path(tempfile.mkdtemp(prefix="quick-bench-"))  # never overwrite real results with a quick check
    out.mkdir(exist_ok=True)
    # Raw file: one case per line, with the latency of every request.
    text = json.dumps(report | {"full_gateway": "@1", "comparison": "@2"}, indent=2)
    for mark, rows in (("@1", full), ("@2", comparison)):
        text = text.replace(f'"{mark}"', "[\n    " + ",\n    ".join(json.dumps(r) for r in rows) + "\n  ]")
    (out / "simulated.json").write_text(text + "\n", encoding="utf-8")
    (out / "simulated.md").write_text(markdown(report), encoding="utf-8")
    print(markdown(report))
    print(f"Saved to {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    asyncio.run(main(20 if parser.parse_args().quick else 500))
