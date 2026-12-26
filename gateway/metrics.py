"""Numbers for Prometheus, served at /metrics.

Labels are only names from gateway.yaml, HTTP statuses and fixed words from this code. App
names, keys, prompts and anything else a caller sends are never used as labels.

With several workers each one counts for itself. prometheus-client then keeps the counts in
files, and /metrics adds them up (PROMETHEUS_MULTIPROC_DIR, set by serve.py).
"""
import os

from prometheus_client import CONTENT_TYPE_LATEST as CONTENT_TYPE
from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.multiprocess import MultiProcessCollector

from .breaker import State
from .config import Config
from .providers import Kind

SKIPPED = "skipped_open_circuit"
SECONDS = (0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 15, 30, 60)

REQUESTS = Counter("gateway_requests", "Requests received", ["route", "status"])
LATENCY = Histogram("gateway_request_seconds", "Time from request to response", ["route", "status"], buckets=SECONDS)
ERRORS = Counter("gateway_errors", "Error responses, by reason", ["code"])
CALLS = Counter("gateway_provider_calls", "Calls sent to a provider, retries included", ["provider", "target", "outcome"])
CALL_SECONDS = Histogram("gateway_provider_call_seconds", "Time of one provider call", ["provider", "target"], buckets=SECONDS)
SKIPS = Counter("gateway_circuit_skips", "Times a target was skipped because its circuit was open", ["target"])
RETRIES = Counter("gateway_retries", "Second and later calls to the same target within one request", ["provider", "target"])
FALLBACKS = Counter("gateway_fallbacks", "Times a request moved on to the next target of its route", ["route", "target"])
TOKENS = Counter("gateway_tokens", "Tokens of answered requests, as reported by the provider", ["target", "type"])
UNKNOWN_COST = Counter("gateway_unknown_cost_calls", "Calls to paid models that timed out. The provider may still bill them, "
                       "and their cost is in no other number here", ["provider", "target"])
COST = Counter("gateway_estimated_cost_usd", "Tokens of answered requests times the prices in gateway.yaml", ["target"])


def request_done(route: str, status: int, seconds: float):
    REQUESTS.labels(route, status).inc()
    LATENCY.labels(route, status).observe(seconds)


def attempts_done(config: Config, route: str, attempts: list):
    previous, called = None, set()
    for a in attempts:
        if previous is not None and a.target != previous:
            FALLBACKS.labels(route, a.target).inc()  # the target it moved to
        previous = a.target
        if a.outcome == SKIPPED:
            SKIPS.labels(a.target).inc()
            continue
        provider = config.targets[a.target].provider
        CALLS.labels(provider, a.target, str(a.outcome)).inc()
        CALL_SECONDS.labels(provider, a.target).observe(a.latency_ms / 1000)
        if a.outcome == Kind.TIMEOUT and config.targets[a.target].is_paid:
            UNKNOWN_COST.labels(provider, a.target).inc()
        if a.target in called:
            RETRIES.labels(provider, a.target).inc()
        called.add(a.target)


def answer_done(target: str, input_tokens: int, output_tokens: int, cost_usd: float):
    TOKENS.labels(target, "input").inc(input_tokens)
    TOKENS.labels(target, "output").inc(output_tokens)
    COST.labels(target).inc(cost_usd)


class _Current:
    """Values that are read at the moment of the scrape instead of being counted."""
    def __init__(self, circuits: dict[str, str], redis_up: bool):
        self.circuits, self.redis_up = circuits, redis_up

    def collect(self):
        state = GaugeMetricFamily("gateway_circuit_state", "1 for the state the circuit is in, 0 for the others",
                                  labels=["target", "state"])
        for target, current in self.circuits.items():
            for s in State:
                state.add_metric([target, str(s)], int(current == s))
        yield state
        yield GaugeMetricFamily("gateway_redis_up", "1 if Redis answers", value=int(self.redis_up))


def render(circuits: dict[str, str], redis_up: bool) -> bytes:
    now = CollectorRegistry()
    now.register(_Current(circuits, redis_up))
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        counts = CollectorRegistry()
        MultiProcessCollector(counts)
    else:
        counts = REGISTRY
    return generate_latest(counts) + generate_latest(now)
