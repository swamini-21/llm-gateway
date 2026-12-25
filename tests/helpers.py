from gateway.config import Config
from gateway.providers import Completion, Kind, ProviderError

OK = Completion("hello", "stop", 10, 5)


class Clock:
    """A clock the test moves by hand, so no test really waits."""
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeProvider:
    """Plays back a script of errors and answers. The last step repeats."""
    def __init__(self, *script):
        self.script = list(script)
        self.calls = 0

    async def complete(self, req, target, timeout):
        self.calls += 1
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return step

    async def close(self):
        pass


def fail(kind=Kind.SERVER, retry_after=None):
    return ProviderError(kind, "simulated", retry_after)


def make_config(**overrides) -> Config:
    base = {
        "targets": {
            "main": {"provider": "anthropic", "model": "claude-haiku-5-5", "timeout_s": 10,
                     "input_usd_per_mtok": 0.10, "output_usd_per_mtok": 0.50},
            "backup": {"provider": "ollama", "model": "small", "timeout_s": 10,
                       "input_usd_per_mtok": 0, "output_usd_per_mtok": 0},
        },
        "routes": {"default": ["main", "backup"], "main-only": ["main"]},
        "retry": {"max_attempts": 2, "backoff_base_s": 0.5, "backoff_max_s": 4, "deadline_s": 60},
        "breaker": {"window": 4, "min_calls": 3, "failure_rate": 0.75, "cooldown_s": 30},
    }
    return Config.model_validate(base | overrides)
