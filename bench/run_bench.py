"""Failure test: break the main provider on purpose and measure what the app experiences.

    python -m bench.run_bench            # simulated providers, no API key, a few minutes
    python -m bench.run_bench --quick    # fewer requests, to check that it runs

Each setup adds one safety feature, so the table shows what each one is worth. The gateway
runs as a real process and is called over HTTP. Needs Redis at REDIS_URL.
"""
import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx2 as httpx
import yaml

from gateway.store import Store

FAKE, GATEWAY = "http://127.0.0.1:9100", "http://127.0.0.1:9101"
CONCURRENCY = 10
TIMEOUT_S = 2.0   # shorter than the 15 s in gateway.yaml, so the hang test finishes in minutes
COOLDOWN_S = 5.0  # shorter than the 30 s in gateway.yaml, for the same reason
OFF = 1_000_000   # a failure threshold that is never reached: circuit breaker off

SETUPS = {  # name: (route, attempts per target, failures before the circuit opens)
    "No protection": ("claude-only", 1, OFF),
    "Retry": ("claude-only", 2, OFF),
    "Retry + fallback": ("default", 2, OFF),
    "Retry + fallback + breaker": ("default", 2, 5),
}
SCENARIOS = ["healthy", "flaky", "rate_limited", "outage", "hang"]


def write_config(folder: str, attempts: int, threshold: int) -> str:
    config = yaml.safe_load(Path("gateway.yaml").read_text(encoding="utf-8"))
    config["targets"]["claude-haiku"]["timeout_s"] = TIMEOUT_S
    config["routes"]["default"] = ["claude-haiku", "local-qwen"]  # only these two are simulated
    config["retry"]["max_attempts"] = attempts
    config["breaker"] = {"failure_threshold": threshold, "cooldown_s": COOLDOWN_S}
    path = Path(folder) / "gateway.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(path)


def start(module: str, port: int, env: dict, logfile) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "uvicorn", module, "--port", str(port),
                             "--log-level", "warning"], env=os.environ | env, stdout=logfile, stderr=logfile)


async def wait_until_up(client: httpx.AsyncClient, url: str):
    for _ in range(100):
        try:
            await client.get(url)
            return
        except httpx.TransportError:
            await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} did not start")


async def ask(client: httpx.AsyncClient, key: str, route: str) -> dict:
    started = time.perf_counter()
    r = await client.post(f"{GATEWAY}/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                          json={"model": route, "messages": [{"role": "user", "content": "ping"}]})
    ms = (time.perf_counter() - started) * 1000
    if r.status_code not in (200, 503):
        raise RuntimeError(f"unexpected {r.status_code}: {r.text}")
    ok = r.status_code == 200
    return {"ok": ok, "ms": ms, "fallback": ok and r.json()["gateway"]["used_fallback"]}


async def run_load(client, key, route, n) -> list[dict]:
    queue = iter(range(n))
    results = []

    async def worker():
        for _ in queue:
            results.append(await ask(client, key, route))
    await asyncio.gather(*(worker() for _ in range(CONCURRENCY)))
    return results


def summarize(results: list[dict], calls: dict) -> dict:
    cuts = statistics.quantiles([r["ms"] for r in results], n=100, method="inclusive")
    return {"requests": len(results),
            "success_pct": round(100 * sum(r["ok"] for r in results) / len(results), 1),
            "fallback_pct": round(100 * sum(r["fallback"] for r in results) / len(results), 1),
            "p50_ms": round(cuts[49]), "p95_ms": round(cuts[94]),
            "claude_calls": calls["claude_calls"]}


async def measure_recovery(client, key) -> dict:
    """Outage, then the provider comes back. How long until the main model serves again?"""
    await client.post(f"{FAKE}/control/outage")
    await run_load(client, key, "default", 30)
    await client.post(f"{FAKE}/control/healthy")
    started, failed = time.perf_counter(), 0
    while time.perf_counter() - started < 60:
        r = await ask(client, key, "default")
        failed += not r["ok"]
        if r["ok"] and not r["fallback"]:
            return {"seconds_to_main_model": round(time.perf_counter() - started, 1), "failed_requests": failed}
        await asyncio.sleep(0.1)
    raise RuntimeError("the main model never came back")


async def main(n: int):
    results, recovery = [], None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, \
            open(Path(folder) / "log.txt", "w") as logfile:
        fake = start("bench.fake_providers:app", 9100, {"CLAUDE_FORWARD": "0"}, logfile)
        try:
            async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
                await wait_until_up(client, f"{FAKE}/docs")
                db = str(Path(folder) / "bench.db")
                app_name = f"bench-{int(time.time())}"  # new name, so old Redis counters don't matter
                key = Store(db).create_app(app_name, 1_000_000, 1000)
                for setup, (route, attempts, threshold) in SETUPS.items():
                    for scenario in SCENARIOS:
                        # A new gateway each time, so no circuit state carries over.
                        gateway = start("gateway.main:app", 9101, {
                            "GATEWAY_CONFIG": write_config(folder, attempts, threshold), "GATEWAY_DB": db,
                            "ANTHROPIC_API_KEY": "fake", "ANTHROPIC_BASE_URL": f"{FAKE}/claude",
                            "OLLAMA_URL": f"{FAKE}/ollama", "NO_PROXY": "127.0.0.1"}, logfile)
                        try:
                            await wait_until_up(client, f"{GATEWAY}/health")
                            await client.post(f"{FAKE}/control/healthy")
                            await run_load(client, key, route, CONCURRENCY)  # warm up connections
                            await client.post(f"{FAKE}/control/{scenario}")
                            load = await run_load(client, key, route, n)
                            calls = (await client.post(f"{FAKE}/control/healthy")).json()
                            row = {"setup": setup, "scenario": scenario, **summarize(load, calls)}
                            results.append(row)
                            print(row, flush=True)
                            if threshold != OFF and scenario == "outage":
                                await asyncio.sleep(COOLDOWN_S + 1)
                                await ask(client, key, route)  # close the circuit first
                                recovery = await measure_recovery(client, key)
                                print("recovery", recovery, flush=True)
                        finally:
                            gateway.terminate()
                            gateway.wait()
        finally:
            fake.terminate()
            fake.wait()

    out = Path("bench/results")
    out.mkdir(exist_ok=True)
    report = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "providers": "simulated",
              "concurrency": CONCURRENCY, "claude_timeout_s": TIMEOUT_S, "cooldown_s": COOLDOWN_S,
              "results": results, "recovery": recovery}
    (out / "simulated.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("\n| Scenario | Setup | Answered | By backup | p50 | p95 | Calls to Claude |\n|---|---|---|---|---|---|---|")
    for s in SCENARIOS:
        for r in (r for r in results if r["scenario"] == s):
            print(f"| {s} | {r['setup']} | {r['success_pct']}% | {r['fallback_pct']}% "
                  f"| {r['p50_ms']} ms | {r['p95_ms']} ms | {r['claude_calls']} |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    asyncio.run(main(20 if parser.parse_args().quick else 200))
