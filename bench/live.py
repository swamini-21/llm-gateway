"""Live failure test: real Claude and real Ollama, only the outage is simulated.

    python -m bench.live

Needs ANTHROPIC_API_KEY in .env, Ollama running with the model from gateway.yaml, and Redis
(docker compose up -d redis). Claude is called through bench/fake_providers.py, which passes
calls on to the real API until the outage starts. About 20 short Claude answers, well under $0.01.
Uses gateway.yaml exactly as shipped.
"""
import asyncio
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx2 as httpx
from dotenv import load_dotenv

from gateway.store import Store

from .run_bench import FAKE, GATEWAY, start, summarize, wait_until_up

TOPICS = ["a checking account", "a credit card grace period", "a wire transfer", "an overdraft fee",
          "an annual percentage rate", "a prepaid card", "a direct deposit", "a stop payment order",
          "a cashier's check", "a certificate of deposit", "a routing number", "a chargeback",
          "a credit limit", "a balance transfer", "a mortgage escrow account", "a minimum payment",
          "a remittance", "a debit card hold", "a late fee", "a savings account"]


async def ask(client, key, topic) -> dict:
    started = time.perf_counter()
    r = await client.post(f"{GATEWAY}/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                          json={"messages": [{"role": "user", "content": f"In two sentences, what is {topic}?"}]})
    ms = (time.perf_counter() - started) * 1000
    if r.status_code != 200:
        return {"ok": False, "ms": ms, "fallback": False, "cost": 0, "error": r.text}
    body = r.json()
    return {"ok": bool(body["choices"][0]["message"]["content"].strip()), "ms": ms,
            "fallback": body["gateway"]["used_fallback"], "cost": body["gateway"]["cost_usd"]}


async def phase(client, key, mode) -> dict:
    await client.post(f"{FAKE}/control/{mode}")
    results = [await ask(client, key, topic) for topic in TOPICS]  # one at a time, like a single user
    calls = (await client.post(f"{FAKE}/control/healthy")).json()
    for r in results:
        if not r["ok"]:
            print("  not answered:", r.get("error", "empty answer"))
    row = {"phase": mode, **summarize(results, calls), "first_ms": round(results[0]["ms"]),
           "cost_usd": round(sum(r["cost"] for r in results), 6)}
    print(row, flush=True)
    if mode == "healthy" and row["fallback_pct"]:
        print("  Warning: Claude did not answer everything while healthy. Check the API key before using this run.")
    return row


async def main():
    load_dotenv()
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise SystemExit("ANTHROPIC_API_KEY is missing from .env")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, \
            open(Path(folder) / "log.txt", "w") as logfile:
        db = str(Path(folder) / "live.db")
        key = Store(db).create_app(f"live-{int(time.time())}", 1000, 1.00)
        fake = start("bench.fake_providers:app", 9100, {"CLAUDE_FORWARD": "1"}, logfile)
        gateway = start("gateway.main:app", 9101,
                        {"GATEWAY_DB": db, "ANTHROPIC_BASE_URL": f"{FAKE}/claude"}, logfile)
        try:
            async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
                await wait_until_up(client, f"{FAKE}/docs")
                await wait_until_up(client, f"{GATEWAY}/health")
                rows = [await phase(client, key, "healthy"), await phase(client, key, "outage")]
        finally:
            gateway.terminate()
            fake.terminate()
            gateway.wait()
            fake.wait()
    out = Path("bench/results/live.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "providers": "real, outage simulated", "phases": rows}, indent=2), encoding="utf-8")
    print(f"Saved to {out}")


if __name__ == "__main__":
    asyncio.run(main())
