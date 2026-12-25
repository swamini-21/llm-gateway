"""Real processes: a real Redis that is killed under load, and a gateway with several workers.

Skipped where `redis-server` is not installed (Windows). GitHub Actions installs it.
"""
import asyncio
import os
import shutil
import subprocess
import sys
import time

import httpx2 as httpx
import pytest
import yaml

from gateway.store import Store

pytestmark = pytest.mark.skipif(not shutil.which("redis-server"), reason="redis-server is not installed")
REDIS, FAKE, GATEWAY = 9210, 9211, 9212
URL = f"http://127.0.0.1:{GATEWAY}"
COST = (100 * 0.10 + 20 * 0.50) / 1e6  # what bench/fake_providers.py reports per answer: $0.00002


def redis_server():
    p = subprocess.Popen(["redis-server", "--port", str(REDIS), "--save", "", "--appendonly", "no"],
                         stdout=subprocess.DEVNULL)
    for _ in range(100):
        if subprocess.run(["redis-cli", "-p", str(REDIS), "ping"], capture_output=True).stdout.strip() == b"PONG":
            return p
        time.sleep(0.05)
    raise RuntimeError("redis-server did not start")


@pytest.fixture
def system(tmp_path):
    """Starts Redis, the fake providers and a gateway with n workers."""
    running = {}

    def start(workers, **changes):
        config = yaml.safe_load(open("gateway.yaml", encoding="utf-8")) | changes
        config["routes"]["default"] = ["claude-haiku", "local-qwen"]
        (tmp_path / "gateway.yaml").write_text(yaml.safe_dump(config))
        env = os.environ | {
            "GATEWAY_CONFIG": str(tmp_path / "gateway.yaml"), "GATEWAY_DB": str(tmp_path / "g.db"),
            "REDIS_URL": f"redis://127.0.0.1:{REDIS}/0", "WEB_CONCURRENCY": str(workers),
            "ANTHROPIC_API_KEY": "fake", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{FAKE}/claude",
            "OLLAMA_URL": f"http://127.0.0.1:{FAKE}/ollama", "NO_PROXY": "127.0.0.1", "CLAUDE_FORWARD": "0"}
        running["redis"] = redis_server()
        running["fake"] = subprocess.Popen([sys.executable, "-m", "uvicorn", "bench.fake_providers:app", "--port",
                                            str(FAKE), "--log-level", "warning"],
                                           env=env | {"WEB_CONCURRENCY": "1"})  # uvicorn reads it as well
        running["gateway"] = subprocess.Popen([sys.executable, "-m", "gateway.serve", "--port", str(GATEWAY),
                                               "--log-level", "warning"], env=env, stderr=subprocess.DEVNULL)
        for url in (f"http://127.0.0.1:{FAKE}/docs", f"{URL}/health"):
            for _ in range(200):
                try:
                    httpx.get(url, trust_env=False)
                    break
                except httpx.TransportError:
                    time.sleep(0.1)
        time.sleep(1)  # let the other workers come up too
        return Store(str(tmp_path / "g.db")), running

    yield start
    for p in running.values():
        p.terminate()
        p.wait()


def ask_many(key, n, concurrency=20, during=None):
    async def main():
        async with httpx.AsyncClient(trust_env=False, timeout=30,
                                     limits=httpx.Limits(max_keepalive_connections=0)) as client:  # spread over workers
            queue, out = iter(range(n)), []

            async def worker():
                for _ in queue:
                    r = await client.post(f"{URL}/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                                          json={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100})
                    out.append((r.status_code, r.json().get("error", {}).get("code")))
            await asyncio.gather(*(worker() for _ in range(concurrency)), *([during()] if during else []))
            return out
    return asyncio.run(main())


def test_budget_holds_with_three_workers_while_redis_is_killed_and_restarted(system):
    store, running = system(3)
    budget = 0.012  # 600 answers
    key = store.create_app("a", 1_000_000, budget)

    async def kill_and_restart():
        for _ in range(2):
            await asyncio.sleep(0.4)
            running["redis"].kill()
            running["redis"].wait()
            await asyncio.sleep(0.4)
            running["redis"] = await asyncio.to_thread(redis_server)

    results = ask_many(key, 1000, during=kill_and_restart)
    answered = results.count((200, None))
    assert set(results) == {(200, None), (429, "budget_exceeded")}
    assert store.spent_usd("a") == pytest.approx(answered * COST, abs=1e-12)
    assert 0.98 * budget < store.spent_usd("a") <= budget


def test_workers_share_circuit_rate_limit_and_metrics(system):
    store, running = system(3, breaker={"window": 5, "min_calls": 5, "failure_rate": 1, "cooldown_s": 60})
    limited = store.create_app("limited", 10, 1.0)
    results = ask_many(limited, 40)
    assert results.count((200, None)) == 10

    key = store.create_app("a", 1_000_000, 1.0)
    httpx.post(f"http://127.0.0.1:{FAKE}/control/overloaded", trust_env=False)
    for _ in range(10):
        ask_many(key, 3, concurrency=1)
    calls = httpx.post(f"http://127.0.0.1:{FAKE}/control/healthy", trust_env=False).json()["claude_calls"]
    assert calls == 5  # not 5 per worker

    text = httpx.get(f"{URL}/metrics", trust_env=False).text
    assert 'gateway_requests_total{route="default",status="200"} 40.0' in text
    assert 'gateway_requests_total{route="default",status="429"} 30.0' in text
    assert 'gateway_circuit_state{state="open",target="claude-haiku"} 1.0' in text
