import re

import pytest
from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families

from gateway import admin
from gateway.providers import Kind

from .helpers import OK, fail, make_config
from .test_api import BODY, gateway  # noqa: F401  (fixture)


@pytest.fixture
def change():
    """How much a counter went up since the test started. Counters are global, so tests share them."""
    before = {}
    for family in REGISTRY.collect():
        for s in family.samples:
            before[s.name, tuple(sorted(s.labels.items()))] = s.value

    def get(name, **labels):
        return (REGISTRY.get_sample_value(name, labels) or 0) - before.get((name, tuple(sorted(labels.items()))), 0)
    return get


def scrape(post):
    r = post.client.get("/metrics")
    assert r.status_code == 200
    return {(s.name, *sorted(s.labels.items())): s.value
            for f in text_string_to_metric_families(r.text) for s in f.samples}


def test_healthy_request(gateway, change):  # noqa: F811
    post, _ = gateway()
    post()
    assert change("gateway_requests_total", route="default", status="200") == 1
    assert change("gateway_request_seconds_count", route="default", status="200") == 1
    assert change("gateway_provider_calls_total", provider="anthropic", target="main", outcome="ok") == 1
    assert change("gateway_retries_total", provider="anthropic", target="main") == 0
    assert change("gateway_fallbacks_total", route="default", target="backup") == 0
    assert change("gateway_tokens_total", target="main", type="input") == OK.input_tokens
    assert change("gateway_tokens_total", target="main", type="output") == OK.output_tokens
    assert change("gateway_estimated_cost_usd_total", target="main") == pytest.approx((10 * 0.10 + 5 * 0.50) / 1e6)


def test_retry_fallback_and_open_circuit(gateway, change):  # noqa: F811
    post, _ = gateway(main=[fail()])
    for _ in range(3):
        post()
    # Threshold 3: request 1 makes 2 calls, request 2 makes 1 and its retry is skipped, request 3 is skipped.
    assert change("gateway_provider_calls_total", provider="anthropic", target="main", outcome=str(Kind.SERVER)) == 3
    assert change("gateway_retries_total", provider="anthropic", target="main") == 1
    assert change("gateway_circuit_skips_total", target="main") == 2
    assert change("gateway_fallbacks_total", route="default", target="backup") == 3
    seen = scrape(post)
    assert seen["gateway_circuit_state", ("state", "open"), ("target", "main")] == 1
    assert seen["gateway_circuit_state", ("state", "closed"), ("target", "main")] == 0
    assert seen["gateway_circuit_state", ("state", "closed"), ("target", "backup")] == 1
    assert seen["gateway_redis_up",] == 1


def test_timeouts_of_paid_models_have_unknown_cost(gateway, change, capsys):  # noqa: F811
    post, store = gateway(main=[fail(Kind.TIMEOUT)], backup=[fail(Kind.TIMEOUT)])
    assert post().status_code == 503
    assert change("gateway_unknown_cost_calls_total", provider="anthropic", target="main") == 2
    assert change("gateway_unknown_cost_calls_total", provider="ollama", target="backup") == 0  # free, so the cost is known
    assert change("gateway_estimated_cost_usd_total", target="main") == 0  # no price is made up for them
    admin.report(store, 24, make_config())
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("test-app"))
    assert line.split()[-2:] == ["$0.00000", "2"]


def test_other_errors_are_not_unknown_cost(gateway, change, capsys):  # noqa: F811
    post, store = gateway(main=[fail()])
    post()
    assert change("gateway_unknown_cost_calls_total", provider="anthropic", target="main") == 0
    admin.report(store, 24, make_config())
    assert next(x for x in capsys.readouterr().out.splitlines() if x.startswith("test-app")).split()[-1] == "0"


def test_refused_requests_are_counted(gateway, change):  # noqa: F811
    post, _ = gateway(rpm=1)
    post()
    post()
    post(key="gw_wrong")
    post(BODY | {"stream": True})
    assert change("gateway_requests_total", route="default", status="429") == 1
    assert change("gateway_requests_total", route="none", status="401") == 1
    assert change("gateway_requests_total", route="none", status="422") == 1
    assert change("gateway_errors_total", code="rate_limited") == 1


def test_nothing_a_caller_sends_becomes_a_label(gateway):  # noqa: F811
    post, store = gateway()
    key = store.create_app("private-app-name", 100, 1.0)
    post(key=key)
    post(BODY | {"model": "made-up-model-name"}, key=key)
    post(key="gw_guessed_key")
    text = post.client.get("/metrics").text
    for private in ("secret question", "hello", "gw_", "private-app-name", "made-up-model-name"):
        assert private not in text
    ours = "\n".join(line for line in text.splitlines() if line.startswith("gateway_"))
    assert set(re.findall(r'[{,](\w+)="', ours)) <= {
        "route", "status", "code", "provider", "target", "outcome", "type", "state", "le"}
