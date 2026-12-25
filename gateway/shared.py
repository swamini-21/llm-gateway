"""The connection to Redis, which holds what all gateway workers share: rate counts and circuits.

Redis is allowed to fail. Every user of this file has a backup in its own memory, so a dead
Redis makes the shared numbers less exact but never stops a request.
"""
import logging
import time

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

log = logging.getLogger("gateway.redis")
PAUSE_S = 1.0  # after a failure, leave Redis alone this long, so waiting for it doesn't add up


def connect(url: str) -> redis.Redis:
    # Short timeouts and no retries: a dead Redis must not slow down every request.
    return redis.Redis.from_url(url, socket_connect_timeout=0.25, socket_timeout=0.25,
                                retry=Retry(NoBackoff(), 0))


class SharedRedis:
    def __init__(self, client: redis.Redis, clock=time.monotonic):
        self.client = client
        self.clock = clock
        self.paused_until = float("-inf")
        self.was_down = False

    def script(self, source: str):
        """A Lua script runs as one step inside Redis, so two requests can't interleave."""
        return self.client.register_script(source)

    async def run(self, script, key: str, *args):
        """Runs a script, or raises RedisError. The caller then uses its own memory."""
        if self.clock() < self.paused_until:
            raise RedisError("Redis failed a moment ago")
        try:
            result = await script(keys=[key], args=args)
        except RedisError as e:
            self.paused_until = self.clock() + PAUSE_S
            if not self.was_down:
                log.error("Redis unavailable, each worker now uses its own memory: %s", e)
            self.was_down = True
            raise
        if self.was_down:
            log.warning("Redis is back")
            self.was_down = False
        return result

    async def healthy(self) -> bool:
        try:
            return bool(await self.client.ping())
        except RedisError:
            return False

    async def close(self):
        await self.client.aclose()
