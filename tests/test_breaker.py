from gateway.breaker import CircuitBreaker, State

from .helpers import Clock


def opened(clock):
    b = CircuitBreaker(4, 3, 0.75, 30, clock)
    for _ in range(3):
        b.failure(b.acquire())
    return b


def play(results, window=20, min_calls=15, failure_rate=0.75):
    """1 is a failed call, 0 one that worked."""
    b = CircuitBreaker(window, min_calls, failure_rate, 30, Clock())
    for r in results:
        permit = b.acquire()
        if permit is None:
            return b
        b.failure(permit) if r == "1" else b.success(permit)
    return b


def test_opens_when_the_minimum_number_of_calls_all_failed():
    assert play("1" * 14).state is State.CLOSED
    b = play("1" * 15)
    assert b.state is State.OPEN
    assert b.acquire() is None


def test_opens_at_the_failure_rate_and_not_below():
    assert play("0" * 5 + "1" * 14).state is State.CLOSED  # 14 of 19
    assert play("0" * 5 + "1" * 15).state is State.OPEN    # 15 of 20 is 75%


def test_failures_in_a_row_are_not_enough():
    # Under load, errors overtake slower answers. The first design opened here after 5.
    assert play("1" * 8 + "0" * 17).state is State.CLOSED


def test_only_the_last_calls_count():
    assert play("0" * 1000 + "1" * 15).state is State.OPEN
    assert play("1" * 14 + "0" * 20 + "1" * 14).state is State.CLOSED


def test_memory_starts_empty_after_recovery():
    b = play("1" * 15)
    b.clock.now += 30
    b.success(b.acquire())
    for _ in range(14):
        b.failure(b.acquire())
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
    b = CircuitBreaker(4, 3, 0.75, 30, clock)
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
    b = CircuitBreaker(1, 1, 1, 30, clock, lease_s=12)
    b.failure(b.acquire())
    clock.now += 30
    assert b.acquire().is_probe
    clock.now += 11
    assert b.acquire() is None
    clock.now += 1
    assert b.acquire().is_probe


def test_a_silent_provider_opens_the_circuit_after_a_few_timeouts():
    b = play("0" * 20)
    for _ in range(4):
        b.failure(b.acquire(), timed_out=True)
    assert b.state is State.CLOSED
    b.failure(b.acquire(), timed_out=True)
    assert b.state is State.OPEN


def test_calls_that_started_together_and_time_out_together_are_not_enough():
    b = play("")
    permits = [b.acquire() for _ in range(25)]
    for p in permits[:17]:
        b.success(p)  # most got an answer while the other 8 were waiting
    for p in permits[17:]:
        b.failure(p, timed_out=True)
    assert b.state is State.CLOSED


def test_a_good_answer_restarts_the_timeout_count():
    b = play("")
    for ok in [False] * 4 + [True] + [False] * 4:
        b.success(b.acquire()) if ok else b.failure(b.acquire(), timed_out=True)
    assert b.state is State.CLOSED
