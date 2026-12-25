"""The HTTP service. Order of work for each request:

key check -> validate -> rate limit -> reserve budget -> router -> settle budget -> log

Start it with `python -m gateway.serve`.
"""
import asyncio
import logging
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import metrics
from .config import Config, load_config
from .limits import RateLimiter
from .providers import AnthropicProvider, OllamaProvider, OpenAIProvider
from .router import AllProvidersFailed, RequestRejected, Router
from .schemas import ChatRequest
from .shared import SharedRedis, connect
from .store import App, Store, utc_now

log = logging.getLogger("gateway")
bearer = HTTPBearer(auto_error=False)


def error(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    metrics.ERRORS.labels(code).inc()
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers)


def worst_case_cost(config: Config, route: str, req: ChatRequest) -> float:
    """The most this request could cost on any target in the route.

    A token covers at least one byte of text, so the number of bytes can't be too low in any
    language. The 100 (plus 10 per message) covers the formatting around the messages.
    """
    tokens_in = req.input_bytes + 100 + 10 * len(req.messages)
    return max(config.targets[t].cost_usd(tokens_in, req.max_tokens) for t in config.routes[route])


async def current_app(request: Request,
                      creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> App:
    app = await asyncio.to_thread(request.app.state.store.find_app, creds.credentials) if creds else None
    if app is None:
        raise HTTPException(401, "missing or unknown gateway key")
    return app


async def circuits(state) -> dict[str, str]:
    return {name: str(await b.state()) for name, b in state.router.breakers.items()}


def create_app(config: Config | None = None, providers: dict | None = None,
               store: Store | None = None, shared: SharedRedis | None = None) -> FastAPI:
    """Everything can be passed in, so tests run without real providers, Redis or keys."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = config or load_config()
        provs = providers or {"anthropic": AnthropicProvider(), "openai": OpenAIProvider(),
                              "ollama": OllamaProvider()}
        app.state.config = cfg
        app.state.store = store or Store(os.getenv("GATEWAY_DB", "data/gateway.db"))
        app.state.shared = shared or SharedRedis(connect(os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")))
        app.state.limiter = RateLimiter(app.state.shared, workers=int(os.getenv("WEB_CONCURRENCY") or 1))
        app.state.router = Router(cfg, provs, app.state.shared)
        yield
        for p in provs.values():
            await p.close()
        await app.state.shared.close()

    api = FastAPI(title="LLM Gateway", lifespan=lifespan)

    @api.exception_handler(HTTPException)
    async def on_http_error(_, exc: HTTPException):
        return error(exc.status_code, "unauthorized" if exc.status_code == 401 else "error", exc.detail)

    @api.exception_handler(RequestValidationError)
    async def on_invalid(_, exc: RequestValidationError):
        # Say which field is wrong, without echoing the prompt back.
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'][1:])}: {e['msg']}" for e in exc.errors())
        return error(422, "invalid_request", problems)

    @api.exception_handler(sqlite3.Error)
    async def on_database_error(_, exc: sqlite3.Error):
        # Without the database, neither the app's key nor its budget can be checked.
        log.error("database unavailable, request refused: %s", exc)
        return error(503, "limits_unavailable", "the gateway can't check this app's key or budget right now",
                     {"retry-after": "5"})

    @api.middleware("http")
    async def measure(request: Request, call_next):
        if request.url.path != "/v1/chat/completions":
            return await call_next(request)
        started, status = time.perf_counter(), 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            # The route is set only after it is known to exist, so a caller can't invent labels.
            metrics.request_done(getattr(request.state, "route", "none"), status, time.perf_counter() - started)

    @api.post("/v1/chat/completions")
    async def chat(req: ChatRequest, request: Request, app: App = Depends(current_app)):
        started = time.perf_counter()
        state, config = request.app.state, request.app.state.config
        request_id = uuid.uuid4().hex
        if req.model not in config.routes:
            return error(404, "unknown_route", f"model must be one of: {', '.join(config.routes)}")

        request.state.route = req.model
        result, attempts, cost = None, [], 0.0
        wait = await state.limiter.check(app.name, app.requests_per_minute, request_id)
        if wait:
            response = error(429, "rate_limited", f"limit is {app.requests_per_minute} requests per minute",
                             {"retry-after": str(wait)})
        else:
            reserved = worst_case_cost(config, req.model, req)
            day = await asyncio.to_thread(state.store.reserve_budget, app.name, reserved, app.daily_budget_usd)
            if day is None:
                response = error(429, "budget_exceeded",
                                 f"daily budget of ${app.daily_budget_usd:.2f} reached, resets at 00:00 UTC")
            else:
                try:
                    result = await state.router.complete(req.model, req)
                    attempts = result.attempts
                    c = result.completion
                    cost = result.target.cost_usd(c.input_tokens, c.output_tokens)
                except RequestRejected as e:
                    attempts = e.attempts
                    response = error(400, "rejected_by_provider", str(e))
                except AllProvidersFailed as e:
                    attempts = e.attempts
                    response = error(503, "all_providers_failed", "no model could answer, try again later",
                                     {"retry-after": str(e.retry_after)})
                finally:
                    try:
                        await asyncio.to_thread(state.store.settle_budget, app.name, day, reserved, cost)
                    except sqlite3.Error:  # keep the answer. The full reservation stays counted.
                        log.exception("could not settle the budget of request %s", request_id)

        latency_ms = round((time.perf_counter() - started) * 1000)
        metrics.attempts_done(config, req.model, attempts)
        used_fallback = bool(result) and result.target_name != config.routes[req.model][0]
        if result:
            metrics.answer_done(result.target_name, c.input_tokens, c.output_tokens, cost)
            response = JSONResponse({
                "id": request_id, "object": "chat.completion", "created": int(time.time()),
                "model": result.target.model,
                "choices": [{"index": 0, "finish_reason": c.finish_reason,
                             "message": {"role": "assistant", "content": c.text}}],
                "usage": {"prompt_tokens": c.input_tokens, "completion_tokens": c.output_tokens,
                          "total_tokens": c.input_tokens + c.output_tokens},
                # Extra block: the app can see, and tell its user, that a backup model answered.
                "gateway": {"served_by": result.target_name, "used_fallback": used_fallback,
                            "cost_usd": cost, "latency_ms": latency_ms,
                            "attempts": [{"target": a.target, "outcome": a.outcome,
                                          "latency_ms": a.latency_ms} for a in attempts]},
            })
        response.headers["x-request-id"] = request_id
        try:
            await asyncio.to_thread(state.store.log_request, {
                "request_id": request_id, "created_at": utc_now(), "app": app.name, "route": req.model,
                "status": response.status_code, "served_by": result.target_name if result else None,
                "used_fallback": int(used_fallback),
                "input_tokens": result.completion.input_tokens if result else 0,
                "output_tokens": result.completion.output_tokens if result else 0,
                "cost_usd": cost, "latency_ms": latency_ms}, attempts)
        except Exception:  # a full disk must not throw away an answer we already have
            log.exception("could not log request %s", request_id)
        return response

    @api.get("/health")
    async def health(request: Request):
        state = request.app.state
        return {"status": "ok",
                "redis": "ok" if await state.shared.healthy()
                         else "down (rate limits and circuits are kept per worker, budgets still enforced)",
                "circuits": await circuits(state)}

    @api.get("/metrics")
    async def prometheus(request: Request):
        state = request.app.state
        body = metrics.render(await circuits(state), await state.shared.healthy())
        return Response(body, media_type=metrics.CONTENT_TYPE)

    return api


load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx2").setLevel(logging.WARNING)  # one line per provider call is noise
app = create_app()
