"""Whole gateway: Redis stops and returns while requests are running, and budgets must hold."""
import asyncio
import contextlib
import sqlite3

import fakeredis
import httpx2 as httpx
import pytest

from gateway.main import create_app
from gateway.providers import Completion
from gateway.shared import SharedRedis
from gateway.store import Store

from .helpers import FakeProvider, make_config

ANSWER = Completion("hello", "stop", 1_000, 400)
COST = (1_000 * 0.10 + 400 * 0.50) / 1e6  # $0.0003
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 1000}


class Slow(FakeProvider):
    async def complete(self, req, target, timeout):
        await asyncio.sleep(0.01)
        return await super().complete(req, target, timeout)


@contextlib.asynccontextmanager
async def gateway(store, server, provider=None):
    provider = provider or Slow(ANSWER)
    app = create_app(make_config(), {"anthropic": provider, "ollama": Slow(ANSWER)}, store,
                     SharedRedis(fakeredis.FakeAsyncRedis(server=server)))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
            yield client


def test_budget_is_exact_while_redis_comes_and_goes(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.shared.PAUSE_S", 0)  # so every switch below is noticed at once
    store, server = Store(str(tmp_path / "g.db")), fakeredis.FakeServer()
    budget = 0.02
    key = store.create_app("a", 100_000, budget)
    highest = 0.0

    async def main():
        nonlocal highest
        async with gateway(store, server) as client:
            async def ask():
                nonlocal highest
                r = await client.post("/v1/chat/completions", json=BODY, headers={"authorization": f"Bearer {key}"})
                highest = max(highest, store.spent_usd("a"))  # settled cost plus open reservations
                return r

            async def switch_redis():
                while True:
                    server.connected = not server.connected
                    await asyncio.sleep(0.007)  # shorter than a request, so it changes in the middle of many

            switching = asyncio.create_task(switch_redis())
            responses = []
            for _ in range(12):
                responses += await asyncio.gather(*(ask() for _ in range(25)))
            switching.cancel()
            return responses

    responses = asyncio.run(main())
    answered = [r for r in responses if r.status_code == 200]
    refused = [r.json()["error"]["code"] for r in responses if r.status_code != 200]
    assert set(refused) == {"budget_exceeded"}
    assert highest <= budget
    # Nothing missed and nothing counted twice: what was recorded is what the answers cost.
    assert store.spent_usd("a") == pytest.approx(len(answered) * COST, abs=1e-12)
    # The budget was really used: another request no longer fits.
    assert store.reserve_budget("a", 0.0007, budget) is None


def test_requests_are_answered_and_limited_with_redis_down(tmp_path):
    store, server = Store(str(tmp_path / "g.db")), fakeredis.FakeServer()
    server.connected = False
    key = store.create_app("a", 5, 1.0)

    async def main():
        async with gateway(store, server) as client:
            head = {"authorization": f"Bearer {key}"}
            rs = await asyncio.gather(*(client.post("/v1/chat/completions", json=BODY, headers=head) for _ in range(20)))
            assert sorted(r.status_code for r in rs) == [200] * 5 + [429] * 15
            assert "budgets still enforced" in (await client.get("/health")).json()["redis"]
    asyncio.run(main())


@pytest.mark.parametrize("redis_up", [True, False])
def test_refused_when_the_budget_cannot_be_checked(tmp_path, monkeypatch, redis_up):
    store, server = Store(str(tmp_path / "g.db")), fakeredis.FakeServer()
    server.connected = redis_up
    key = store.create_app("a", 100, 1.0)
    provider = Slow(ANSWER)

    def broken(*_):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(store, "reserve_budget", broken)

    async def main():
        async with gateway(store, server, provider) as client:
            r = await client.post("/v1/chat/completions", json=BODY, headers={"authorization": f"Bearer {key}"})
            assert (r.status_code, r.json()["error"]["code"]) == (503, "limits_unavailable")
            assert provider.calls == 0  # nothing was sent, so nothing was spent
    asyncio.run(main())


def test_answer_is_kept_and_reservation_stays_if_settling_fails(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "g.db"))
    key = store.create_app("a", 100, 1.0)

    def broken(*_):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "settle_budget", broken)

    async def main():
        async with gateway(store, fakeredis.FakeServer()) as client:
            r = await client.post("/v1/chat/completions", json=BODY, headers={"authorization": f"Bearer {key}"})
            assert r.status_code == 200
    asyncio.run(main())
    assert store.spent_usd("a") > COST  # too high rather than too low
