"""Circuit breaker: stop calling a provider that keeps failing, then test it again later.

    CLOSED     normal, calls go through. Most of the recent calls failed -> OPEN
    OPEN       calls are skipped. After the cooldown -> HALF_OPEN
    HALF_OPEN  one test call goes through. It works -> CLOSED, it fails -> OPEN

"Most" is a share of the last calls, not a number of failures in a row. Under load, errors come
back faster than answers, so several can arrive in a row while the provider mostly works.

A provider that never replies has its own, faster rule, because every such call makes a user wait
for the full timeout. A few timeouts open the circuit if no good answer arrived since those calls
began. That second part matters: calls that start together also time out together, and an answer
in the meantime proves that the provider works.

This is the in-memory version. shared_breaker.py shares the same rules between workers.
"""
import time
from dataclasses import dataclass
from enum import StrEnum


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class Permit:
    is_probe: bool
    token: str = ""  # names the holder of a test call, when the state is shared
    answers: int = 0  # good answers so far when the call began


class CircuitBreaker:
    # No lock needed: asyncio runs one piece of code at a time, and nothing here awaits.
    def __init__(self, window: int, min_calls: int, failure_rate: float, cooldown_s: float, clock=time.monotonic,
                 lease_s: float = float("inf"), max_timeouts: int = 5):
        self.window = window              # how many results to remember
        self.min_calls = min_calls        # don't judge a provider on fewer results than this
        self.failure_rate = failure_rate  # open when at least this share of them failed
        self.max_timeouts = max_timeouts  # open after this many timeouts without a good answer
        self.cooldown_s = cooldown_s
        self.clock = clock
        self.lease_s = lease_s  # how long a test call may take before another request may test
        self.state = State.CLOSED
        self.recent = ""  # last results, newest at the end: 1 failed, 0 worked
        self.answers = 0  # good answers so far
        self.silent = 0   # timeouts since the last good answer
        self.opened_at = 0.0
        self.probe_until = 0.0

    def acquire(self) -> Permit | None:
        """Ask to make a call. None means skip this provider."""
        if self.state is State.CLOSED:
            return Permit(is_probe=False, answers=self.answers)
        cooled_down = self.state is State.OPEN and self.seconds_until_probe() == 0
        lease_over = self.state is State.HALF_OPEN and self.clock() >= self.probe_until
        if cooled_down or lease_over:
            self.state = State.HALF_OPEN
            self.probe_until = self.clock() + self.lease_s
            return Permit(is_probe=True)
        return None  # still cooling down, or another request is already testing it

    def success(self, permit: Permit):
        if permit.is_probe:
            self.state = State.CLOSED  # with an empty memory, see _open
        elif self.state is State.CLOSED:
            self._remember("0")
        else:
            return  # a late result
        self.answers += 1
        self.silent = 0

    def failure(self, permit: Permit, timed_out: bool = False):
        # Results from calls that started before the breaker opened arrive late. Ignore them.
        if permit.is_probe:
            self._open()
        elif self.state is State.CLOSED:
            self._remember("1")
            if timed_out and permit.answers == self.answers:
                self.silent += 1
            calls, failed = len(self.recent), self.recent.count("1")
            mostly_failing = calls >= self.min_calls and failed >= self.failure_rate * calls
            if mostly_failing or self.silent >= self.max_timeouts:
                self._open()

    def abandon(self, permit: Permit):
        """The call ended without telling us anything (cancelled). Let another request test."""
        if permit.is_probe:
            self.state = State.OPEN  # the cooldown already passed, so the next call is a probe

    def copy(self, state: State, recent: str, answers: int, silent: int, wait_s: float):
        """Take over the shared state, so this worker can carry on alone if Redis fails."""
        self.state, self.recent, self.answers, self.silent = state, recent, answers, silent
        if state is State.OPEN:
            self.opened_at = self.clock() + wait_s - self.cooldown_s
        elif state is State.HALF_OPEN:
            self.probe_until = self.clock() + wait_s

    def seconds_until_probe(self) -> float:
        if self.state is State.CLOSED:
            return 0.0
        return max(0.0, self.opened_at + self.cooldown_s - self.clock())

    def _remember(self, result: str):
        self.recent = (self.recent + result)[-self.window:]

    def _open(self):
        self.state = State.OPEN
        self.opened_at = self.clock()
        self.recent = ""
        self.silent = 0
