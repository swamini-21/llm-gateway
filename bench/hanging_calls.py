"""What each circuit breaker setup does when 30% of calls never get a reply. SIMULATED providers.

    python -m bench.hanging_calls            # about 4 minutes, no API key, free
    python -m bench.hanging_calls --quick    # to check that it runs

This is the known weak spot of the gateway: 25 requests at a time, and the main provider works
for 70% of the calls. The setups take turns and run several times, because results vary a lot.
Needs Redis (docker compose up -d redis). Results go to bench/results/hanging_calls.json and .md.

There is no cost column. The simulated backup stands for the free local model and every answer has
the same made-up token count, so a cost would say nothing about real use.
"""
import argparse
import asyncio
import json
import os
import platform
import statistics
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import httpx2 as httpx

from .run_bench import COOLDOWN_S, FAKE_BACKUP, OFF, TIMEOUT_S, Bench, start_fake, stop, wait_until_up

SCENARIO, CONCURRENCY, RUNS = "some_hang", 25, 3
NEVER = 1_000_000
SETUPS = {  # name: changes to the circuit breaker. Retry and fallback are always on.
    "No circuit breaker": OFF,
    # "All of the last 5 calls failed" is the same rule as "5 failures in a row".
    "5 failures in a row (first design)": {"window": 5, "min_calls": 5, "failure_rate": 1.0, "max_timeouts": NEVER},
    "75% rule only": {"max_timeouts": NEVER},
    "75% rule and 5 timeouts (used now)": {},
}


def summarize(runs: list[dict]) -> list[dict]:
    """One row per setup: the median of its runs, with the lowest and highest for the backup's share."""
    rows = []
    for setup in SETUPS:
        mine = [r for r in runs if r["setup"] == setup]
        backup = [r["answered_by_backup"] for r in mine]
        rows.append({
            "setup": setup, "runs": len(mine), "requests": sum(r["requests"] for r in mine),
            "completed": sum(r["completed"] for r in mine),
            **{key: statistics.median(r[key] for r in mine) for key in (
                "answered_by_main", "answered_by_backup", "p50_ms", "p95_ms", "p99_ms", "throughput_rps",
                "claude_calls", "provider_calls", "timed_out_calls")},
            "answered_by_backup_range": [min(backup), max(backup)],
            "circuit_opened_in_runs": sum(r["detection_s"] is not None for r in mine)})
    return rows


def markdown(report: dict) -> str:
    c = report["conditions"]
    lines = [
        "# When 30% of calls never get a reply", "",
        "**These numbers come from simulated providers, not from real models.** "
        '"Completed" means the app received an HTTP 200 answer, not that the answer was correct.', "",
        f"- Run {report['run_at']} on {c['machine']}, {c['requests_per_run']} requests per run, {c['concurrency']} at a time, "
        f"{c['runs_per_setup']} runs per setup, taking turns",
        f"- Provider timeout {c['provider_timeout_s']:g} s, cooldown {c['cooldown_s']:g} s, 2 attempts per provider, 1 gateway worker",
        "- Medians over the runs. Completed is the total. The brackets show the lowest and highest run", "",
        "| Circuit breaker | Completed | Answered by main | Answered by backup | p50 | p95 | p99 | Requests/s "
        "| Provider calls | Of which timed out | Circuit opened |",
        "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in report["summary"]:
        low, high = r["answered_by_backup_range"]
        lines.append(
            f"| {r['setup']} | {r['completed']}/{r['requests']} | {r['answered_by_main']:g} | {r['answered_by_backup']:g} ({low}-{high}) "
            f"| {r['p50_ms']:g} ms | {r['p95_ms']:g} ms | {r['p99_ms']:g} ms | {r['throughput_rps']:g} | {r['provider_calls']:g} "
            f"| {r['timed_out_calls']:g} | in {r['circuit_opened_in_runs']} of {r['runs']} runs |")
    lines += ["", "No cost is shown, because the simulated backup stands for a free local model and all token counts are made up. "
              "With a paid main provider, each timed-out call may still be billed."]
    return "\n".join(lines) + "\n"


async def main(requests: int, runs: int, out: Path):
    results = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, \
            open(Path(folder) / "log.txt", "w") as logfile:
        backup = start_fake(FAKE_BACKUP, logfile)
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            bench = Bench(client, folder, logfile, requests)
            try:
                await wait_until_up(client, f"{FAKE_BACKUP}/docs")
                await bench.start_provider()
                for run in range(1, runs + 1):
                    for setup, breaker in SETUPS.items():
                        r = await bench.case(setup, SCENARIO, CONCURRENCY, ("default", 2, breaker), f"{setup}/{run}")
                        results.append({"run": run} | r | {
                            "answered_by_main": r["completed"] - r["answered_by_backup"],
                            "provider_calls": round(r["provider_calls_per_request"] * r["requests"])})
            finally:
                await bench.redis.aclose()
                stop(backup)
                if bench.fake:
                    stop(bench.fake)
    report = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "providers": "SIMULATED",
        "completed_means": "HTTP 200 received, not a correct answer",
        "conditions": {"scenario": "30% of calls to the main provider never get a reply", "requests_per_run": requests,
                       "runs_per_setup": runs, "concurrency": CONCURRENCY, "provider_timeout_s": TIMEOUT_S, "cooldown_s": COOLDOWN_S,
                       "machine": f"{platform.system()}, {os.cpu_count()} CPUs, Python {platform.python_version()}"},
        "summary": summarize(results)}
    # One run per line, with the latency of every request.
    text = json.dumps(report | {"runs": "@"}, indent=2).replace(
        '"@"', "[\n    " + ",\n    ".join(json.dumps(r) for r in results) + "\n  ]")
    (out / "hanging_calls.json").write_text(text + "\n", encoding="utf-8")
    (out / "hanging_calls.md").write_text(markdown(report), encoding="utf-8")
    print(markdown(report))
    print(f"Saved to {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    if parser.parse_args().quick:  # never overwrite real results with a quick check
        asyncio.run(main(50, 1, Path(tempfile.mkdtemp(prefix="quick-bench-"))))
    else:
        asyncio.run(main(500, RUNS, Path("bench/results")))
