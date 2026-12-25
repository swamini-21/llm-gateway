from gateway.breaker import CircuitBreaker, State

from .helpers import Clock


def opened(clock):
    b = CircuitBreaker(3, 30, clock)
    for _ in range(3):
        b.failure(b.acquire())
    return b


def test_opens_after_failures_in_a_row():
    b = opened(Clock())
    assert b.state is State.OPEN
    assert b.acquire() is None


def test_a_success_resets_the_count():
    b = CircuitBreaker(3, 30, Clock())
    for ok in (False, False, True, False, False):
        permit = b.acquire()
        b.success(permit) if ok else b.failure(permit)
    assert b.state is State.CLOSED


def test_only_one_probe_after_cooldown():
    clock = Clock()
    b = opened(clock)
    clock.now += 29.9
    assert b.acquire() is None
    clock.now += 0.1
    probe = b.acquire()
    assert probe.is_probe
    assert b.acquire() is None  # everyone else keeps using the fallback
    b.success(probe)
    assert b.state is State.CLOSED


def test_failed_probe_starts_a_new_cooldown():
    clock = Clock()
    b = opened(clock)
    clock.now += 30
    b.failure(b.acquire())
    assert b.state is State.OPEN
    assert b.seconds_until_probe() == 30


def test_cancelled_probe_lets_the_next_request_test():
    clock = Clock()
    b = opened(clock)
    clock.now += 30
    b.abandon(b.acquire())
    assert b.acquire().is_probe


def test_late_results_do_not_change_an_open_breaker():
    clock = Clock()
    b = CircuitBreaker(3, 30, clock)
    slow_ok, slow_bad = b.acquire(), b.acquire()
    for _ in range(3):
        b.failure(b.acquire())
    clock.now += 10
    b.success(slow_ok)
    b.failure(slow_bad)
    assert b.state is State.OPEN
    assert b.seconds_until_probe() == 20


def test_a_probe_that_never_reports_back_runs_out():
    clock = Clock()
    b = CircuitBreaker(1, 30, clock, lease_s=12)
    b.failure(b.acquire())
    clock.now += 30
    assert b.acquire().is_probe
    clock.now += 11
    assert b.acquire() is None
    clock.now += 1
    assert b.acquire().is_probe
