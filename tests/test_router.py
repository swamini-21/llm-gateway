import asyncio

import pytest

from gateway.breaker import State
from gateway.providers import Kind
from gateway.router import AllProvidersFailed, RequestRejected, Router
from gateway.schemas import ChatRequest

from .helpers import OK, Clock, FakeProvider, fail, make_config

REQ = ChatRequest(messages=[{"role": "user", "content": "hi"}])


def setup(main, backup=None, **overrides):
    clock = Clock()
    main, backup = FakeProvider(*main), FakeProvider(*(backup or [OK]))
    router = Router(make_config(**overrides), {"anthropic": main, "ollama": backup},
                    clock=clock, sleep=clock.sleep, rand=lambda: 1.0)
    return router, main, backup, clock


def ask(router, route="default"):
    return asyncio.run(router.complete(route, REQ))


def outcomes(result):
    return [(a.target, str(a.outcome)) for a in result.attempts]


def test_healthy_provider_answers_alone():
    router, _, backup, _ = setup([OK])
    assert ask(router).target_name == "main"
    assert backup.calls == 0


@pytest.mark.parametrize("kind", [Kind.TIMEOUT, Kind.CONNECTION, Kind.RATE_LIMIT, Kind.SERVER])
def test_temporary_error_is_retried(kind):
    router, main, backup, clock = setup([fail(kind), OK])
    assert ask(router).target_name == "main"
    assert (main.calls, backup.calls, clock.sleeps) == (2, 0, [0.5])


def test_falls_back_when_retries_run_out():
    router, *_ = setup([fail()])
    result = ask(router)
    assert result.target_name == "backup"
    assert outcomes(result) == [("main", "server_error"), ("main", "server_error"), ("backup", "ok")]


def test_config_error_falls_back_without_retrying():
    router, main, _, clock = setup([fail(Kind.CONFIG)])
    assert ask(router).target_name == "backup"
    assert (main.calls, clock.sleeps) == (1, [])


def test_bad_request_is_returned_to_the_caller():
    router, _, backup, _ = setup([fail(Kind.BAD_REQUEST)])
    with pytest.raises(RequestRejected):
        ask(router)
    assert backup.calls == 0
    assert router.breakers["main"].own.recent == "0"


def test_bad_request_on_the_backup_does_not_blame_the_caller():
    router, *_ = setup([fail()], [fail(Kind.BAD_REQUEST)])
    with pytest.raises(AllProvidersFailed):
        ask(router)


def test_short_retry_after_is_respected():
    router, _, _, clock = setup([fail(Kind.RATE_LIMIT, retry_after=3), OK])
    assert ask(router).target_name == "main"
    assert clock.sleeps == [3]


def test_long_retry_after_goes_straight_to_the_backup():
    router, main, _, clock = setup([fail(Kind.RATE_LIMIT, retry_after=20)])
    assert ask(router).target_name == "backup"
    assert (main.calls, clock.sleeps) == (1, [])


def test_open_circuit_skips_the_provider_then_recovers():
    router, main, _, clock = setup([fail(), fail(), fail(), OK])
    ask(router)  # 2 failures
    ask(router)  # 3rd failure opens the circuit, so the retry is skipped
    assert router.breakers["main"].own.state is State.OPEN
    assert main.calls == 3
    assert outcomes(ask(router)) == [("main", "skipped_open_circuit"), ("backup", "ok")]
    assert main.calls == 3
    clock.now += 30
    assert ask(router).target_name == "main"
    assert router.breakers["main"].own.state is State.CLOSED


def test_everything_down():
    router, *_ = setup([fail()], [fail()])
    with pytest.raises(AllProvidersFailed) as e:
        ask(router)
    assert len(e.value.attempts) == 4


def test_deadline_stops_the_chain():
    retry = {"max_attempts": 5, "backoff_base_s": 4, "backoff_max_s": 4, "deadline_s": 10}
    router, main, _, clock = setup([fail()], retry=retry, breaker={"window": 99, "min_calls": 99})
    ask(router)
    assert clock.sleeps == [4, 4]  # a third wait would pass the deadline, so it moves on
    assert main.calls == 3


def test_a_hanging_provider_is_cut_off():
    class Hanging(FakeProvider):
        async def complete(self, req, target, timeout):
            self.calls += 1
            await asyncio.sleep(60)

    config = make_config()
    config.targets["main"].timeout_s = 0.02
    config.retry.backoff_base_s = 0
    router = Router(config, {"anthropic": Hanging(OK), "ollama": FakeProvider(OK)})
    result = ask(router)
    assert outcomes(result) == [("main", "timeout"), ("main", "timeout"), ("backup", "ok")]


def test_cancelled_probe_does_not_block_the_circuit():
    async def run():
        class Hanging(FakeProvider):
            async def complete(self, req, target, timeout):
                await asyncio.sleep(60)

        clock = Clock()
        router = Router(make_config(), {"anthropic": Hanging(OK), "ollama": FakeProvider(OK)}, clock=clock)
        breaker = router.breakers["main"].own
        for _ in range(3):
            breaker.failure(breaker.acquire())
        clock.now += 30
        task = asyncio.create_task(router.complete("default", REQ))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert breaker.acquire().is_probe

    asyncio.run(run())


def test_only_timeouts_count_as_silence():
    for kind, opens in ((Kind.TIMEOUT, True), (Kind.SERVER, False)):
        router, *_ = setup([fail(kind)], breaker={"max_timeouts": 4})
        ask(router)
        ask(router)
        assert (router.breakers["main"].own.state is State.OPEN) == opens
