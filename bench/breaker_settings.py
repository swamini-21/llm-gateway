"""How the circuit breaker settings in gateway.yaml were chosen. A model, not a measurement.

    python -m bench.breaker_settings     # about 20 seconds, needs nothing

It plays 1,000 random loads of 500 requests for each setting. Errors come back in 3 ms and answers
in 55 ms, as in the simulated benchmark, with one retry after a random wait up to 0.5 s.
A good setting rarely opens at 30% failures and doesn't need many failed calls in a full outage.
"""
import heapq
import random
from itertools import count

LOADS, REQUESTS = 1000, 500
IN_A_ROW = "5 failures in a row (first design)"
SETTINGS = [IN_A_ROW, (20, 10, 0.6), (20, 10, 0.8), (20, 12, 0.8), (20, 15, 0.7), (20, 15, 0.75), (30, 15, 0.7)]


def failures_until_open(setting, users: int, failure_share: float, seed: int, healthy_before: int = 0) -> int | None:
    """Plays one load. None means the circuit never opened."""
    rng, order, events = random.Random(seed), count(), []
    recent, in_a_row, sent, failures = "0" * healthy_before, 0, 0, 0

    def call(now, attempt):
        failed = rng.random() < failure_share
        heapq.heappush(events, (now + (0.003 if failed else 0.055), next(order), attempt, failed))

    for _ in range(users):
        call(0, 1)
        sent += 1
    while events:
        now, _, attempt, failed = heapq.heappop(events)
        if failed is None:  # end of a wait
            call(now, attempt)
            continue
        failures += failed
        if setting == IN_A_ROW:
            in_a_row = in_a_row + 1 if failed else 0
            opened = in_a_row >= 5
        else:
            window, min_calls, rate = setting
            recent = (recent + str(int(failed)))[-window:]
            opened = failed and len(recent) >= min_calls and recent.count("1") >= rate * len(recent)
        if opened:
            return failures
        if failed and attempt == 1:
            heapq.heappush(events, (now + rng.random() * 0.5, next(order), 2, None))
        elif sent < REQUESTS:
            sent += 1
            wait = 0.15 if failed else 0  # the backup answers before this user asks again
            heapq.heappush(events, (now + wait, next(order), 1, None))
    return None


def main():
    print(f"{'remember / at least / failed':<36}{'opens at 30% failures, users = 1':>34}{'10':>7}{'25':>7}{'failed calls to open in an outage':>36}")
    for s in SETTINGS:
        by_accident = [sum(failures_until_open(s, users, 0.3, seed) is not None for seed in range(LOADS)) / LOADS
                       for users in (1, 10, 25)]
        name = s if s == IN_A_ROW else f"{s[0]} / {s[1]} / {s[2]:.0%}"
        print(f"{name:<36}{by_accident[0]:>34.1%}{by_accident[1]:>7.1%}{by_accident[2]:>7.1%}"
              f"{failures_until_open(s, 1, 1.0, 0, healthy_before=50):>36}")


if __name__ == "__main__":
    main()
