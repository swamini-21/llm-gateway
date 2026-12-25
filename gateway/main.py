"""The HTTP service. Order of work for each request:

key check -> validate -> rate limit -> reserve budget -> router -> settle budget -> log
"""
import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Config, load_config
from .limits import Limiter, connect
from .providers import AnthropicProvider, OllamaProvider, OpenAIProvider
from .router import AllProvidersFailed, RequestRejected, Router
from .schemas import ChatRequest
from .store import App, Store, utc_now

log = logging.getLogger("gateway")
bearer = HTTPBearer(auto_error=False)


def error(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers)


def worst_case_cost(config: Config, route: str, req: ChatRequest) -> float:
    """The most this request could cost on any target in the route.

    One token per 2 characters is on the high side for English, which is what a reservation needs.
    """
    tokens_in = req.input_chars // 2 + 100
    return max(config.targets[t].cost_usd(tokens_in, req.max_tokens) for t in config.routes[route])


async def current_app(request: Request,
                      creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> App:
    app = await asyncio.to_thread(request.app.state.store.find_app, creds.credentials) if creds else None
    if app is None:
        raise HTTPException(401, "missing or unknown gateway key")
    return app


def create_app(config: Config | None = None, providers: dict | None = None,
               store: Store | None = None, limiter: Limiter | None = None) -> FastAPI:
    """Everything can be passed in, so tests run without real providers, Redis or keys."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = config or load_config()
        provs = providers or {"anthropic": AnthropicProvider(), "openai": OpenAIProvider(),
                              "ollama": OllamaProvider()}
        app.state.config = cfg
        app.state.store = store or Store(os.getenv("GATEWAY_DB", "data/gateway.db"))
        app.state.limiter = limiter or Limiter(connect(os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")))
        app.state.router = Router(cfg, provs)
        yield
        for p in provs.values():
            await p.close()
        await app.state.limiter.redis.aclose()

    api = FastAPI(title="LLM Gateway", lifespan=lifespan)

    @api.exception_handler(HTTPException)
    async def on_http_error(_, exc: HTTPException):
        return error(exc.status_code, "unauthorized" if exc.status_code == 401 else "error", exc.detail)

    @api.exception_handler(RequestValidationError)
    async def on_invalid(_, exc: RequestValidationError):
        # Say which field is wrong, without echoing the prompt back.
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'][1:])}: {e['msg']}" for e in exc.errors())
        return error(422, "invalid_request", problems)

    @api.post("/v1/chat/completions")
    async def chat(req: ChatRequest, request: Request, app: App = Depends(current_app)):
        started = time.perf_counter()
        state, config = request.app.state, request.app.state.config
        request_id = uuid.uuid4().hex
        if req.model not in config.routes:
            return error(404, "unknown_route", f"model must be one of: {', '.join(config.routes)}")

        result, attempts, cost = None, [], 0.0
        wait = await state.limiter.check_rate(app.name, app.requests_per_minute, request_id)
        if wait:
            response = error(429, "rate_limited", f"limit is {app.requests_per_minute} requests per minute",
                             {"retry-after": str(wait)})
        else:
            reserved = worst_case_cost(config, req.model, req)
            budget_key = await state.limiter.reserve(app.name, reserved, app.daily_budget_usd)
            if budget_key is None:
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
                    await state.limiter.settle(budget_key, reserved, cost)

        latency_ms = round((time.perf_counter() - started) * 1000)
        used_fallback = bool(result) and result.target_name != config.routes[req.model][0]
        if result:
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
                "redis": "ok" if await state.limiter.healthy() else "down (limits not enforced)",
                "circuits": {name: b.state for name, b in state.router.breakers.items()}}

    return api


load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx2").setLevel(logging.WARNING)  # one line per provider call is noise
app = create_app()
