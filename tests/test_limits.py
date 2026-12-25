import asyncio
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import fakeredis
import pytest
from redis.exceptions import RedisError

from gateway.limits import RateLimiter
from gateway.shared import PAUSE_S, SharedRedis, connect
from gateway.store import Store

from .helpers import Clock


def run(test, workers=1):
    """Gives the test one rate limiter per worker, all on the same fake Redis."""
    async def main():
        time, server = Clock(), fakeredis.FakeServer()
        clients = [fakeredis.FakeAsyncRedis(server=server) for _ in range(workers)]
        await test([RateLimiter(SharedRedis(c, clock=time), workers, now=time) for c in clients], time, server)
        for c in clients:
            await c.aclose()
    asyncio.run(main())


async def allowed(limiter, limit, n, app="a"):
    waits = await asyncio.gather(*(limiter.check(app, limit, uuid.uuid4().hex) for _ in range(n)))
    return waits.count(0)


def test_sliding_window():
    async def check(limiters, time, _):
        limiter, = limiters
        assert await limiter.check("a", 2, "r1") == 0
        time.now += 30
        assert await limiter.check("a", 2, "r2") == 0
        assert await limiter.check("a", 2, "r3") == 30  # r1 leaves the window in 30 s
        assert await limiter.check("b", 2, "r4") == 0   # other apps are not affected
        time.now += 30.1
        assert await limiter.check("a", 2, "r5") == 0
        assert await limiter.check("a", 2, "r6") > 0    # r2 and r5 are still inside
    run(check)


def test_workers_share_one_limit():
    async def check(limiters, *_):
        assert sum([await allowed(w, 5, 20) for w in limiters]) == 5
    run(check, workers=3)


def test_redis_down_the_limit_still_holds():
    async def check(limiters, _, server):
        server.connected = False
        assert await allowed(limiters[0], 5, 20) == 5
    run(check)


def test_redis_down_each_worker_gets_a_share():
    async def check(limiters, _, server):
        server.connected = False
        assert [await allowed(w, 10, 20) for w in limiters] == [3, 3, 3]  # 9 in total, not 30
    run(check, workers=3)


def test_no_fresh_limit_when_redis_stops_or_returns_empty():
    async def check(limiters, time, server):
        limiter, = limiters
        assert await allowed(limiter, 10, 6) == 6
        server.connected = False
        assert await allowed(limiter, 10, 20) == 4  # the 6 from before still count
        server.connected = True
        await fakeredis.FakeAsyncRedis(server=server).flushall()  # Redis restarted without its data
        time.now += PAUSE_S
        assert await allowed(limiter, 10, 20) == 0
        time.now += 60
        assert await allowed(limiter, 10, 20) == 10
    run(check)


def test_a_dead_redis_is_not_asked_again_at_once():
    async def main():
        time, calls = Clock(), 0

        async def script(keys, args):
            nonlocal calls
            calls += 1
            raise RedisError("down")

        shared = SharedRedis(connect("redis://localhost:1/0"), clock=time)
        for _ in range(5):
            with pytest.raises(RedisError):
                await shared.run(script, "k")
        assert calls == 1
        time.now += PAUSE_S
        with pytest.raises(RedisError):
            await shared.run(script, "k")
        assert calls == 2
        assert await shared.healthy() is False
        await shared.close()
    asyncio.run(main())


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "gateway.db"))


def test_budget_reserve_and_settle(store):
    day = store.reserve_budget("a", 0.60, 1.00)
    assert store.reserve_budget("a", 0.60, 1.00) is None  # the first one is still reserved
    assert store.reserve_budget("b", 0.60, 1.00)          # other apps are not affected
    store.settle_budget("a", day, 0.60, 0.10)
    assert store.spent_usd("a") == 0.10
    assert store.reserve_budget("a", 0.90, 1.00)          # exactly fits
    assert store.reserve_budget("a", 0.000001, 1.00) is None
    assert store.reserve_budget("a", 0.60, 1.00, day="2099-01-01")  # new day, new budget


def test_first_request_of_the_day_must_fit_too(store):
    assert store.reserve_budget("a", 1.01, 1.00) is None
    assert store.spent_usd("a") == 0


def test_a_request_that_ends_after_midnight_is_settled_on_its_own_day(store):
    day = store.reserve_budget("a", 0.50, 1.00, day="2026-01-01")
    store.settle_budget("a", day, 0.50, 0.20)
    assert (store.spent_usd("a", "2026-01-01"), store.spent_usd("a", "2026-01-02")) == (0.20, 0)


def test_simultaneous_requests_cannot_pass_the_budget(store):
    # Every call opens its own connection, exactly like separate workers do.
    with ThreadPoolExecutor(20) as pool:
        days = list(pool.map(lambda _: store.reserve_budget("a", 0.03, 1.00), range(100)))
    assert sum(d is not None for d in days) == 33
    assert store.spent_usd("a") == 0.99


def test_budget_that_cannot_be_checked_is_an_error_not_a_yes(store):
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TABLE spend")
    with pytest.raises(sqlite3.Error):
        store.reserve_budget("a", 0.01, 1.00)
