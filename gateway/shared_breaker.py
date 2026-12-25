"""The circuit breaker of breaker.py, shared by all workers through Redis.

Same states and rules. Three things are added:

- Redis runs each step as one script and uses its own clock, so workers can't disagree.
- The test call has a lease. If the worker that holds it dies, the lease runs out and another
  request may test. A late answer from the old holder is ignored.
- Every worker keeps an in-memory copy of the last known state. If Redis fails, it carries on
  from that copy alone. The worst case is a few extra calls to a broken provider.
"""
import time
import uuid

from redis.exceptions import RedisError

from .breaker import CircuitBreaker, Permit, State
from .config import Breaker
from .shared import SharedRedis

# Returns {state, recent results, good answers, timeouts, ms until a test is allowed, "", "call" or "probe"}
SCRIPT = """
local op, token, cooldown, lease = ARGV[1], ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
local window, min_calls, failure_rate = tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local max_timeouts, timed_out, answers_before = tonumber(ARGV[8]), ARGV[9] == '1', tonumber(ARGV[10])
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local h = redis.call('HMGET', KEYS[1], 'state', 'recent', 'opened_at', 'probe', 'probe_until', 'answers', 'silent')
local state, recent, opened_at = h[1] or 'closed', h[2] or '', tonumber(h[3] or '0')
local probe, probe_until = h[4] or '', tonumber(h[5] or '0')
local answers, silent = tonumber(h[6] or '0'), tonumber(h[7] or '0')
local grant = ''
local mine = token ~= '' and state == 'half_open' and probe == token

local function open()
  state, recent, silent, opened_at, probe = 'open', '', 0, now, ''
end

if op == 'acquire' then
  if state == 'closed' then
    grant = 'call'
  elseif (state == 'open' and now >= opened_at + cooldown) or (state == 'half_open' and now >= probe_until) then
    state, probe, probe_until, grant = 'half_open', token, now + lease, 'probe'
  end
elseif op == 'success' then
  local on_time = state == 'closed' and token == ''
  if mine then state, probe = 'closed', '' end
  if on_time then recent = string.sub(recent .. '0', -window) end
  if mine or on_time then answers, silent = answers + 1, 0 end
elseif op == 'failure' then
  if mine then
    open()
  elseif state == 'closed' and token == '' then
    recent = string.sub(recent .. '1', -window)
    local _, failed = string.gsub(recent, '1', '')
    if timed_out and answers_before == answers then silent = silent + 1 end
    local mostly_failing = #recent >= min_calls and failed >= failure_rate * #recent
    if mostly_failing or silent >= max_timeouts then open() end
  end
elseif op == 'abandon' and mine then
  state, probe = 'open', ''
end

if op ~= 'read' then
  redis.call('HSET', KEYS[1], 'state', state, 'recent', recent, 'opened_at', opened_at,
             'probe', probe, 'probe_until', probe_until, 'answers', answers, 'silent', silent)
end
local wait = 0
if state == 'open' then wait = math.max(0, opened_at + cooldown - now) end
if state == 'half_open' then wait = math.max(0, probe_until - now) end
return {state, recent, answers, silent, wait, grant}
"""


class SharedBreaker:
    def __init__(self, name: str, own: CircuitBreaker, shared: SharedRedis | None, lease_s: float):
        self.key = f"breaker:{name}"
        self.own = own
        self.shared = shared  # None: memory only, for tests and a single worker without Redis
        self.lease_s = lease_s
        self._script = shared.script(SCRIPT) if shared else None

    async def acquire(self) -> Permit | None:
        """Ask to make a call. None means skip this provider."""
        token = uuid.uuid4().hex
        grant = await self._run("acquire", token)
        if grant is None:
            return self.own.acquire()
        return Permit(is_probe=grant == "probe", token=token, answers=self.own.answers) if grant else None

    async def success(self, permit: Permit):
        if await self._run("success", permit.token if permit.is_probe else "") is None:
            self.own.success(permit)

    async def failure(self, permit: Permit, timed_out: bool = False):
        if await self._run("failure", permit.token if permit.is_probe else "", timed_out, permit.answers) is None:
            self.own.failure(permit, timed_out)

    async def abandon(self, permit: Permit):
        """The call ended without telling us anything (cancelled). Let another request test."""
        if permit.is_probe and await self._run("abandon", permit.token) is None:
            self.own.abandon(permit)

    async def state(self) -> State:
        await self._run("read", "")
        return self.own.state

    def seconds_until_probe(self) -> float:
        return self.own.seconds_until_probe()

    async def _run(self, op: str, token: str, timed_out: bool = False, answers_before: int = 0) -> str | None:
        """What Redis granted ("" for nothing), or None if this worker has to decide alone."""
        if self.shared is None:
            return None
        try:
            state, recent, answers, silent, wait_ms, grant = await self.shared.run(
                self._script, self.key, op, token, int(self.own.cooldown_s * 1000), int(self.lease_s * 1000),
                self.own.window, self.own.min_calls, self.own.failure_rate,
                self.own.max_timeouts, int(timed_out), answers_before)
        except RedisError:
            return None
        self.own.copy(State(_text(state)), _text(recent), int(answers), int(silent), int(wait_ms) / 1000)
        return _text(grant)


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


def make_breaker(name: str, settings: Breaker, timeout_s: float, shared=None, clock=time.monotonic) -> SharedBreaker:
    # A test call can't outlive the target's timeout, so a lease a little longer only runs out
    # when the worker holding it is gone.
    lease_s = timeout_s + 2
    own = CircuitBreaker(settings.window, settings.min_calls, settings.failure_rate, settings.cooldown_s, clock, lease_s,
                         settings.max_timeouts)
    return SharedBreaker(name, own, shared, lease_s)
