"""Requests-per-minute limit for each app, as a sliding window.

Redis counts for all workers together. Each worker also counts the requests it let through
itself. While Redis is down that own count takes over, with an equal share of the limit per
worker. Because it is always up to date, an app doesn't get a fresh limit when Redis stops,
and it doesn't get one when Redis comes back empty.

Daily budgets are not here. They are money, so they live in the database (store.py).
"""
import math
import time
from collections import defaultdict

from redis.exceptions import RedisError

from .shared import SharedRedis

WINDOW_S = 60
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


class RateLimiter:
    def __init__(self, shared: SharedRedis, workers: int = 1, now=time.time):
        self.shared = shared
        self.workers = workers
        self.now = now
        self.own: dict[str, dict[str, float]] = defaultdict(dict)  # app -> request id -> time
        self._window = shared.script(SLIDING_WINDOW)

    async def check(self, app: str, per_minute: int, request_id: str) -> int:
        """0 if allowed, otherwise the number of seconds to wait."""
        # Take a place in our own count before asking Redis. Nothing awaits between the check
        # and the insert, so simultaneous requests can't take the same place.
        wait = self._check_own(app, per_minute, request_id)
        if wait:
            return wait
        try:
            wait = int(await self.shared.run(self._window, f"rate:{app}", int(self.now() * 1000),
                                             WINDOW_S * 1000, per_minute, request_id))
        except RedisError:
            del self.own[app][request_id]
            # Rounded down so the workers together stay inside the limit, but never to zero.
            return self._check_own(app, max(1, per_minute // self.workers), request_id)
        if wait:
            del self.own[app][request_id]
        return wait

    def _check_own(self, app: str, limit: int, request_id: str) -> int:
        now, times = self.now(), self.own[app]
        for old in [r for r, t in times.items() if t <= now - WINDOW_S]:
            del times[old]
        if len(times) >= limit:
            # Free again when enough old requests have left the window.
            blocking = sorted(times.values())[len(times) - limit]
            return max(1, math.ceil(blocking + WINDOW_S - now))
        times[request_id] = now
        return 0
