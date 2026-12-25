"""The circuit shared through Redis. Each "worker" has its own client on the same fake Redis."""
import asyncio
import random

import fakeredis
import pytest

from gateway.breaker import State
from gateway.config import Breaker
from gateway.shared import PAUSE_S, SharedRedis
from gateway.shared_breaker import make_breaker

from .helpers import Clock

THRESHOLD, COOLDOWN, TIMEOUT = 3, 30, 10
LEASE = TIMEOUT + 2
SETTINGS = Breaker(window=4, min_calls=THRESHOLD, failure_rate=0.75, cooldown_s=COOLDOWN)


def run(test, workers=2, monkeypatch=None):
    async def main():
        clock, server = Clock(), fakeredis.FakeServer()
        clients = [fakeredis.FakeAsyncRedis(server=server) for _ in range(workers)]
        # Redis's own clock is moved by the test as well.
        monkeypatch.setattr("time.time", clock)
        breakers = [make_breaker("main", SETTINGS, TIMEOUT, SharedRedis(c, clock), clock) for c in clients]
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


def test_results_of_all_workers_count_together(check):
    async def t(a, b, clock, _):
        for w, ok in ((a, True), (b, False), (a, True), (b, False)):  # 2 of 4 failed
            permit = await w.acquire()
            await (w.success(permit) if ok else w.failure(permit))
        assert await a.state() is State.CLOSED
        await fail_times(1, a)  # last 4 are now: bad, good, bad, bad
        assert await b.state() is State.OPEN
    check(t)


def vars_of(b):
    return b.own.recent, b.own.answers, b.own.silent


def test_timeouts_of_all_workers_count_together(monkeypatch):
    async def t(a, b, clock, _):
        for w in (a, b, a, b):
            await w.failure(await w.acquire(), timed_out=True)
        assert await a.state() is State.CLOSED
        await a.failure(await a.acquire(), timed_out=True)
        assert await b.state() is State.OPEN
    monkeypatch.setitem(globals(), "SETTINGS", Breaker(cooldown_s=COOLDOWN))
    run(t, 2, monkeypatch)


@pytest.mark.parametrize("seed", range(20))
def test_redis_and_memory_follow_the_same_rules(monkeypatch, seed):
    """Random calls against both versions. They must agree after every step."""
    rng = random.Random(seed)
    settings = Breaker(window=6, min_calls=5, failure_rate=0.9, max_timeouts=3, cooldown_s=COOLDOWN)

    async def main():
        clock = Clock()
        monkeypatch.setattr("time.time", clock)
        client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
        both = [make_breaker("x", settings, TIMEOUT, SharedRedis(client, clock), clock),
                make_breaker("x", settings, TIMEOUT, None, clock)]
        held = []
        for _ in range(300):
            action = rng.random()
            if action < 0.5 or not held:
                pair = [await b.acquire() for b in both]
                assert [p and p.is_probe for p in pair][0] == [p and p.is_probe for p in pair][1]
                if pair[0]:
                    held.append((pair, clock.now))
            elif action < 0.95:
                pair, since = held.pop(rng.randrange(len(held)))
                if pair[0].is_probe and clock.now - since >= LEASE:
                    continue  # expired test calls can't happen: the timeout ends them first
                result = rng.choice(["success", "failure", "timeout", "timeout", "abandon"])
                for b, p in zip(both, pair):
                    await (b.failure(p, timed_out=True) if result == "timeout" else getattr(b, result)(p))
            else:
                clock.now += rng.choice([1, 5, COOLDOWN])
            assert await both[0].state() == await both[1].state()
            assert vars_of(both[0]) == vars_of(both[1])
        await client.aclose()
    asyncio.run(main())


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
        await fail_times(THRESHOLD - 1, b)  # the memory starts empty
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
