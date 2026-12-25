"""The fallback routine: timeout -> retry with backoff -> next model, with a circuit breaker."""
import asyncio
import logging
import random
import time
from dataclasses import dataclass, field

from .config import Config, Target
from .providers import RETRYABLE, Completion, Kind, Provider, ProviderError
from .schemas import ChatRequest
from .shared import SharedRedis
from .shared_breaker import make_breaker

log = logging.getLogger("gateway.router")


@dataclass
class Attempt:
    target: str
    outcome: str  # "ok", "skipped_open_circuit", or the error kind
    latency_ms: int = 0


@dataclass
class Result:
    completion: Completion
    target_name: str
    target: Target
    attempts: list[Attempt]


class RequestRejected(Exception):
    """The first provider says the request itself is wrong. The caller has to fix it."""
    def __init__(self, message: str, attempts: list[Attempt]):
        super().__init__(message)
        self.attempts = attempts


@dataclass
class AllProvidersFailed(Exception):
    attempts: list[Attempt] = field(default_factory=list)
    retry_after: int = 1


class Router:
    def __init__(self, config: Config, providers: dict[str, Provider], shared: SharedRedis | None = None,
                 clock=time.monotonic, sleep=asyncio.sleep, rand=random.random):
        self.config = config
        self.providers = providers
        self.clock, self.sleep, self.rand = clock, sleep, rand
        self.breakers = {
            name: make_breaker(name, config.breaker.failure_threshold, config.breaker.cooldown_s,
                               target.timeout_s, shared, clock)
            for name, target in config.targets.items()
        }

    async def complete(self, route: str, req: ChatRequest) -> Result:
        deadline = self.clock() + self.config.retry.deadline_s
        attempts: list[Attempt] = []
        chain = self.config.routes[route]
        for position, name in enumerate(chain):
            completion = await self._try_target(name, req, deadline, attempts, is_first=position == 0)
            if completion:
                return Result(completion, name, self.config.targets[name], attempts)
        wait = min(self.breakers[name].seconds_until_probe() for name in chain)
        raise AllProvidersFailed(attempts, retry_after=max(1, round(wait)))

    async def _try_target(self, name, req, deadline, attempts, is_first) -> Completion | None:
        """Call one target, retrying if it makes sense. None means move on to the next target."""
        target, breaker = self.config.targets[name], self.breakers[name]
        retry = self.config.retry
        for n in range(1, retry.max_attempts + 1):
            time_left = deadline - self.clock()
            if time_left <= 0:
                return None
            permit = await breaker.acquire()
            if permit is None:
                attempts.append(Attempt(name, "skipped_open_circuit"))
                return None

            started = self.clock()
            try:
                completion = await self._call(target, req, min(target.timeout_s, time_left))
            except ProviderError as e:
                attempts.append(Attempt(name, e.kind, self._ms_since(started)))
                log.warning("%s attempt %d failed (%s): %s", name, n, e.kind, e)
                if e.kind is Kind.BAD_REQUEST:
                    await breaker.success(permit)  # it answered, so the provider itself is healthy
                    if is_first:
                        raise RequestRejected(str(e), attempts) from e
                    return None
                await breaker.failure(permit)
                if e.kind not in RETRYABLE or n == retry.max_attempts:
                    return None
                wait = self._wait_before_retry(n, e.retry_after)
                if wait is None or self.clock() + wait >= deadline:
                    return None
                await self.sleep(wait)
            except BaseException:  # cancelled, or a bug: never leave a probe hanging
                await breaker.abandon(permit)
                raise
            else:
                await breaker.success(permit)
                attempts.append(Attempt(name, "ok", self._ms_since(started)))
                return completion
        return None

    async def _call(self, target: Target, req: ChatRequest, timeout: float) -> Completion:
        # HTTP clients time out per read, so a slow trickle could outlive the limit.
        # asyncio.timeout caps the whole call.
        try:
            async with asyncio.timeout(timeout):
                return await self.providers[target.provider].complete(req, target, timeout)
        except TimeoutError as e:
            raise ProviderError(Kind.TIMEOUT, f"no answer within {timeout:.1f}s") from e

    def _wait_before_retry(self, attempt: int, retry_after: float | None) -> float | None:
        retry = self.config.retry
        if retry_after is not None:
            # The provider said when to come back. If that is too long, use the next target instead.
            return retry_after if retry_after <= retry.backoff_max_s else None
        # Exponential backoff with full jitter, so many clients don't all retry at the same moment.
        return self.rand() * min(retry.backoff_max_s, retry.backoff_base_s * 2 ** (attempt - 1))

    def _ms_since(self, started: float) -> int:
        return round((self.clock() - started) * 1000)
