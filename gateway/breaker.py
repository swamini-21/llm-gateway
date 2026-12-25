"""Circuit breaker: stop calling a provider that keeps failing, then test it again later.

    CLOSED     normal, calls go through. Too many failures in a row -> OPEN
    OPEN       calls are skipped. After the cooldown -> HALF_OPEN
    HALF_OPEN  one test call goes through. It works -> CLOSED, it fails -> OPEN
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


class CircuitBreaker:
    # No lock needed: asyncio runs one piece of code at a time, and nothing here awaits.
    def __init__(self, failure_threshold: int, cooldown_s: float, clock=time.monotonic):
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self.clock = clock
        self.state = State.CLOSED
        self.failures = 0
        self.opened_at = 0.0

    def acquire(self) -> Permit | None:
        """Ask to make a call. None means skip this provider."""
        if self.state is State.CLOSED:
            return Permit(is_probe=False)
        if self.state is State.OPEN and self.seconds_until_probe() == 0:
            self.state = State.HALF_OPEN
            return Permit(is_probe=True)
        return None  # still cooling down, or another request is already testing it

    def success(self, permit: Permit):
        if permit.is_probe or self.state is State.CLOSED:
            self.state = State.CLOSED
            self.failures = 0

    def failure(self, permit: Permit):
        # Results from calls that started before the breaker opened arrive late. Ignore them.
        if permit.is_probe:
            self._open()
        elif self.state is State.CLOSED:
            self.failures += 1
            if self.failures >= self.failure_threshold:
                self._open()

    def abandon(self, permit: Permit):
        """The call ended without telling us anything (cancelled). Let another request test."""
        if permit.is_probe:
            self.state = State.OPEN  # the cooldown already passed, so the next call is a probe

    def seconds_until_probe(self) -> float:
        if self.state is State.CLOSED:
            return 0.0
        return max(0.0, self.opened_at + self.cooldown_s - self.clock())

    def _open(self):
        self.state = State.OPEN
        self.opened_at = self.clock()
        self.failures = 0
