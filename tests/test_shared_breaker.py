"""The circuit shared through Redis. Each "worker" has its own client on the same fake Redis."""
import asyncio

import fakeredis
import pytest

from gateway.breaker import State
from gateway.shared import PAUSE_S, SharedRedis
from gateway.shared_breaker import make_breaker

from .helpers import Clock

THRESHOLD, COOLDOWN, TIMEOUT = 3, 30, 10
LEASE = TIMEOUT + 2


def run(test, workers=2, monkeypatch=None):
    async def main():
        clock, server = Clock(), fakeredis.FakeServer()
        clients = [fakeredis.FakeAsyncRedis(server=server) for _ in range(workers)]
        # Redis's own clock is moved by the test as well.
        monkeypatch.setattr("time.time", clock)
        breakers = [make_breaker("main", THRESHOLD, COOLDOWN, TIMEOUT, SharedRedis(c, clock), clock) for c in clients]
        await test(*breakers, clock, server)
        for c in clients:
            await c.aclose()
    asyncio.run(main())


async def fail_times(n, *breakers):
    for i in range(n):
        b = breakers[i % len(breakers)]
        await b.failure(await b.acquire())


@pytest.fixture
def check(monkeypatch):
    return lambda test, workers=2: run(test, workers, monkeypatch)


def test_threshold_counts_failures_of_all_workers(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD - 1, a, b)
        assert await a.state() is State.CLOSED
        await fail_times(1, a)
        assert await b.state() is State.OPEN
    check(t)


def test_a_success_in_any_worker_resets_the_count(check):
    async def t(a, b, clock, _):
        await fail_times(2, a)
        await b.success(await b.acquire())
        await fail_times(2, a)
        assert await b.state() is State.CLOSED
    check(t)


def test_open_circuit_stops_every_worker(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD, a)
        assert await a.acquire() is None and await b.acquire() is None
        assert b.seconds_until_probe() == pytest.approx(COOLDOWN, abs=0.01)
        clock.now += COOLDOWN - 0.1
        assert await b.acquire() is None
    check(t)


def test_half_open_allows_one_probe_across_workers(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD, a)
        clock.now += COOLDOWN
        permits = await asyncio.gather(*(w.acquire() for w in (a, b) * 10))
        granted = [p for p in permits if p]
        assert len(granted) == 1 and granted[0].is_probe
        assert await b.state() is State.HALF_OPEN
    check(t)


def test_recovery_closes_the_circuit_for_everyone(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD, a)
        clock.now += COOLDOWN
        await a.success(await a.acquire())
        assert await b.state() is State.CLOSED
        assert await b.acquire()
        await fail_times(THRESHOLD - 1, b)  # the count starts again from zero
        assert await a.state() is State.CLOSED
    check(t)


def test_failed_probe_starts_a_new_cooldown_for_everyone(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD, a)
        clock.now += COOLDOWN
        await a.failure(await a.acquire())
        assert await b.state() is State.OPEN
        clock.now += COOLDOWN - 0.1
        assert await b.acquire() is None
        clock.now += 0.2
        assert (await b.acquire()).is_probe
    check(t)


def test_cancelled_probe_is_handed_on_at_once(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD, a)
        clock.now += COOLDOWN
        await a.abandon(await a.acquire())
        assert (await b.acquire()).is_probe
    check(t)


def test_worker_that_dies_with_the_probe_does_not_block_the_circuit(check):
    async def t(a, b, clock, _):
        await fail_times(THRESHOLD, a)
        clock.now += COOLDOWN
        lost = await a.acquire()  # and worker a is never heard from again
        clock.now += LEASE - 0.1
        assert await b.acquire() is None
        clock.now += 0.2
        probe = await b.acquire()
        assert probe.is_probe
        await a.success(lost)  # too late: only the current holder decides
        assert await b.state() is State.HALF_OPEN
        await b.success(probe)
        assert await a.state() is State.CLOSED
    check(t)


def test_late_results_do_not_change_an_open_circuit(check):
    async def t(a, b, clock, _):
        slow_ok, slow_bad = await a.acquire(), await b.acquire()
        await fail_times(THRESHOLD, a)
        clock.now += 10
        await a.success(slow_ok)
        await b.failure(slow_bad)
        assert await a.state() is State.OPEN
        assert a.seconds_until_probe() == pytest.approx(20, abs=0.01)
    check(t)


def test_redis_down_an_open_circuit_stays_open_then_recovers(check):
    async def t(a, b, clock, server):
        await fail_times(THRESHOLD, a)
        assert await b.state() is State.OPEN
        server.connected = False
        assert await b.acquire() is None  # known from the copy in memory
        clock.now += COOLDOWN
        await b.success(await b.acquire())
        assert await b.state() is State.CLOSED
    check(t)


def test_redis_down_a_worker_still_protects_itself(check):
    async def t(a, b, clock, server):
        server.connected = False
        await fail_times(THRESHOLD, a)
        assert await a.acquire() is None
        assert await b.acquire()  # not shared for now: b has to find out by itself
    check(t)


def test_redis_dies_while_another_worker_is_testing(check):
    async def t(a, b, clock, server):
        await fail_times(THRESHOLD, a)
        clock.now += COOLDOWN
        await a.acquire()
        assert await b.acquire() is None  # b now remembers "half open", tested by someone else
        server.connected = False
        clock.now += LEASE
        assert (await b.acquire()).is_probe
    check(t)


def test_redis_returns_in_the_middle_of_a_probe(check):
    async def t(a, b, clock, server):
        await fail_times(THRESHOLD, a)
        await b.state()
        server.connected = False
        clock.now += COOLDOWN
        probe = await b.acquire()  # granted by b's own memory
        assert probe.is_probe
        server.connected = True
        clock.now += PAUSE_S
        await b.success(probe)  # Redis doesn't know this probe, so it runs its own
        assert await a.state() is State.OPEN
        await a.success(await a.acquire())
        assert await b.state() is State.CLOSED
    check(t)
