"""Per-app rate limits and daily budgets, kept in Redis so every gateway copy shares them.

If Redis is down the gateway keeps answering without limits ("fail open"). A tool whose job
is to keep apps running should not go down because its counter did.
"""
import logging
import time
from datetime import datetime, timezone

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

log = logging.getLogger("gateway.limits")

# Lua scripts run as one step inside Redis, so two requests can't both take the last slot.
SLIDING_WINDOW = """
local key, now, window, limit = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
if redis.call('ZCARD', key) >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  return math.max(1, math.ceil((tonumber(oldest[2]) + window - now) / 1000))
end
redis.call('ZADD', key, now, ARGV[4])
redis.call('PEXPIRE', key, window)
return 0
"""
RESERVE = """
local spent = tonumber(redis.call('GET', KEYS[1]) or '0')
if spent + tonumber(ARGV[1]) > tonumber(ARGV[2]) then return 0 end
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], 172800)
return 1
"""


def nano(usd: float) -> int:
    """Money is counted in whole billionths of a dollar, because floats drift when added up."""
    return round(usd * 1_000_000_000)


def connect(url: str) -> redis.Redis:
    # Short timeouts and no retries: a dead Redis must not slow down every request.
    return redis.Redis.from_url(url, socket_connect_timeout=0.25, socket_timeout=0.25,
                                retry=Retry(NoBackoff(), 0))


class Limiter:
    def __init__(self, client: redis.Redis, now=time.time):
        self.redis = client
        self.now = now
        self._window = client.register_script(SLIDING_WINDOW)
        self._reserve = client.register_script(RESERVE)

    async def check_rate(self, app: str, per_minute: int, request_id: str) -> int:
        """0 if allowed, otherwise the number of seconds to wait."""
        try:
            return int(await self._window(keys=[f"rate:{app}"],
                                          args=[int(self.now() * 1000), 60_000, per_minute, request_id]))
        except RedisError as e:
            log.error("Redis unavailable, rate limit not enforced: %s", e)
            return 0

    async def reserve(self, app: str, usd: float, daily_budget_usd: float) -> str | None:
        """Set aside the most this request could cost, before the call.

        Returns the budget key to settle later, "" if Redis is down, or None if over budget.
        """
        day = datetime.fromtimestamp(self.now(), timezone.utc).date()
        key = f"spend:{app}:{day}"
        try:
            ok = await self._reserve(keys=[key], args=[nano(usd), nano(daily_budget_usd)])
            return key if int(ok) else None
        except RedisError as e:
            log.error("Redis unavailable, budget not enforced: %s", e)
            return ""

    async def settle(self, key: str, reserved_usd: float, actual_usd: float):
        """Replace the reservation with the real cost."""
        if not key:
            return
        try:
            await self.redis.incrby(key, nano(actual_usd) - nano(reserved_usd))
        except RedisError as e:
            log.error("Redis unavailable, spend not updated: %s", e)

    async def healthy(self) -> bool:
        try:
            return bool(await self.redis.ping())
        except RedisError:
            return False
