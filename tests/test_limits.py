import asyncio

import fakeredis
import pytest

from gateway.limits import Limiter, connect, nano


class Time:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


def run(test):
    async def main():
        time = Time()
        client = fakeredis.FakeAsyncRedis()
        await test(Limiter(client, now=time), time, client)
        await client.aclose()
    asyncio.run(main())


def test_sliding_window():
    async def check(limiter, time, _):
        assert await limiter.check_rate("a", 2, "r1") == 0
        time.now += 30
        assert await limiter.check_rate("a", 2, "r2") == 0
        assert await limiter.check_rate("a", 2, "r3") == 30  # r1 leaves the window in 30 s
        assert await limiter.check_rate("b", 2, "r4") == 0   # other apps are not affected
        time.now += 30.1
        assert await limiter.check_rate("a", 2, "r5") == 0
        assert await limiter.check_rate("a", 2, "r6") > 0    # r2 and r5 are still inside
    run(check)


def test_simultaneous_requests_cannot_pass_the_limit():
    async def check(limiter, *_):
        waits = await asyncio.gather(*(limiter.check_rate("a", 5, f"r{i}") for i in range(20)))
        assert waits.count(0) == 5
    run(check)


def test_budget_reserve_and_settle():
    async def check(limiter, time, client):
        key = await limiter.reserve("a", 0.60, 1.00)
        assert await limiter.reserve("a", 0.60, 1.00) is None  # the first one is still reserved
        await limiter.settle(key, 0.60, 0.10)
        assert int(await client.get(key)) == nano(0.10)
        assert await limiter.reserve("a", 0.60, 1.00)
        time.now += 86_400
        assert await limiter.reserve("a", 0.60, 1.00)  # new day, new budget
    run(check)


def test_simultaneous_requests_cannot_pass_the_budget():
    async def check(limiter, *_):
        keys = await asyncio.gather(*(limiter.reserve("a", 0.30, 1.00) for _ in range(10)))
        assert sum(k is not None for k in keys) == 3
    run(check)


def test_keeps_working_when_redis_is_down():
    async def main():
        limiter = Limiter(connect("redis://localhost:1/0"))
        assert await limiter.check_rate("a", 1, "r1") == 0
        key = await limiter.reserve("a", 0.01, 1.00)
        assert key == ""
        await limiter.settle(key, 0.01, 0.01)
        assert await limiter.healthy() is False
        await limiter.redis.aclose()
    asyncio.run(main())
