"""Provider adapters: one common call in, one common answer or one common error out.

The router never sees an Anthropic, OpenAI or Ollama type. Each adapter translates the request,
and turns that provider's failures into a ProviderError with a kind the router understands.
"""
import os
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import anthropic
import httpx2 as httpx
import openai

from .config import Target
from .schemas import ChatRequest


class Kind(StrEnum):
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    RATE_LIMIT = "rate_limit"
    SERVER = "server_error"
    CONFIG = "config"            # bad key, no credit, unknown model: retrying won't help
    BAD_REQUEST = "bad_request"  # the request itself is wrong


RETRYABLE = {Kind.TIMEOUT, Kind.CONNECTION, Kind.RATE_LIMIT, Kind.SERVER}


class ProviderError(Exception):
    def __init__(self, kind: Kind, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class Completion:
    text: str
    finish_reason: str  # stop | length | content_filter
    input_tokens: int
    output_tokens: int


class Provider(Protocol):
    async def complete(self, req: ChatRequest, target: Target, timeout: float) -> Completion: ...
    async def close(self) -> None: ...


def kind_for_status(status: int) -> Kind:
    if status == 429:
        return Kind.RATE_LIMIT
    if status in (408, 504):
        return Kind.TIMEOUT
    if status in (401, 402, 403, 404):
        return Kind.CONFIG
    if status >= 500 or status == 409:
        return Kind.SERVER
    return Kind.BAD_REQUEST


def parse_retry_after(headers) -> float | None:
    try:
        return max(0.0, float(headers.get("retry-after")))
    except (TypeError, ValueError):  # missing, or in the HTTP-date form
        return None


class AnthropicProvider:
    FINISH = {"end_turn": "stop", "stop_sequence": "stop",
              "max_tokens": "length", "refusal": "content_filter"}

    def __init__(self, client: anthropic.AsyncAnthropic | None = None):
        # The SDK retries twice by default. That is turned off because the router does the
        # retrying: otherwise attempts multiply (2 x 3) and the circuit breaker can't count them.
        self.client = client or anthropic.AsyncAnthropic(max_retries=0)

    async def complete(self, req, target, timeout):
        args = {"model": target.model, "max_tokens": req.max_tokens, "messages": req.turns}
        if req.system:
            args["system"] = req.system
        if "effort" in target.options:
            args["output_config"] = {"effort": target.options["effort"]}
        try:
            resp = await self.client.messages.create(**args, timeout=timeout)
        except anthropic.APITimeoutError as e:  # subclass of APIConnectionError, so it goes first
            raise ProviderError(Kind.TIMEOUT, f"no answer within {timeout:.1f}s") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError(Kind.CONNECTION, "could not connect") from e
        except anthropic.APIStatusError as e:
            raise ProviderError(kind_for_status(e.status_code), f"HTTP {e.status_code}: {e.message}",
                                parse_retry_after(e.response.headers)) from e
        except anthropic.APIError as e:  # a reply the SDK could not read
            raise ProviderError(Kind.SERVER, "unreadable response") from e
        except (anthropic.AnthropicError, TypeError) as e:  # raised before sending, e.g. no API key
            raise ProviderError(Kind.CONFIG, str(e)) from e
        return Completion(
            text="".join(b.text for b in resp.content if b.type == "text"),
            finish_reason=self.FINISH.get(resp.stop_reason, "stop"),
            input_tokens=resp.usage.input_tokens,
            output_tokens=resp.usage.output_tokens,
        )

    async def close(self):
        await self.client.close()


class OpenAIProvider:
    # A 429 normally means "slow down", but these mean "out of money". Waiting won't fix that.
    NO_CREDIT = {"insufficient_quota", "credit_balance_exhausted", "api_key_spend_limit_exceeded",
                 "project_spend_limit_exceeded", "organization_spend_limit_exceeded",
                 "organization_usage_limit_exceeded"}

    def __init__(self, client: openai.AsyncOpenAI | None = None):
        # Unlike Anthropic's, this client can't be created without a key. Without one the gateway
        # still starts, and only the OpenAI targets fail.
        if client is None and os.getenv("OPENAI_API_KEY"):
            client = openai.AsyncOpenAI(max_retries=0)  # the router does the retrying
        self.client = client

    async def complete(self, req, target, timeout):
        if self.client is None:
            raise ProviderError(Kind.CONFIG, "OPENAI_API_KEY is not set")
        messages = req.turns
        if req.system:
            messages = [{"role": "system", "content": req.system}, *messages]
        args = {"model": target.model, "messages": messages, "max_completion_tokens": req.max_tokens}
        if "effort" in target.options:
            args["reasoning_effort"] = target.options["effort"]
        try:
            resp = await self.client.chat.completions.create(**args, timeout=timeout)
        except openai.APITimeoutError as e:  # subclass of APIConnectionError, so it goes first
            raise ProviderError(Kind.TIMEOUT, f"no answer within {timeout:.1f}s") from e
        except openai.APIConnectionError as e:
            raise ProviderError(Kind.CONNECTION, "could not connect") from e
        except openai.APIStatusError as e:
            kind = Kind.CONFIG if {e.code, e.type} & self.NO_CREDIT else kind_for_status(e.status_code)
            raise ProviderError(kind, f"HTTP {e.status_code}: {e.message}",
                                parse_retry_after(e.response.headers)) from e
        except openai.OpenAIError as e:  # a reply the SDK could not read
            raise ProviderError(Kind.SERVER, "unreadable response") from e
        if not resp.choices or not resp.usage:
            raise ProviderError(Kind.SERVER, "unreadable response")
        choice = resp.choices[0]
        refused = choice.message.refusal or choice.finish_reason == "content_filter"
        return Completion(
            text=choice.message.content or choice.message.refusal or "",
            finish_reason="content_filter" if refused else "length" if choice.finish_reason == "length" else "stop",
            input_tokens=resp.usage.prompt_tokens,
            output_tokens=resp.usage.completion_tokens,
        )

    async def close(self):
        if self.client:
            await self.client.close()


class OllamaProvider:
    def __init__(self, base_url: str | None = None, transport=None):
        self.client = httpx.AsyncClient(
            base_url=base_url or os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"),
            transport=transport)

    async def complete(self, req, target, timeout):
        messages = req.turns
        if req.system:
            messages = [{"role": "system", "content": req.system}, *messages]
        body = {
            "model": target.model, "messages": messages, "stream": False,
            "think": target.options.get("think", False),
            "keep_alive": target.options.get("keep_alive", "30m"),
            # num_ctx is set on purpose: past its context size Ollama cuts the prompt silently.
            "options": {"num_predict": req.max_tokens, "num_ctx": target.options.get("num_ctx", 16384)},
        }
        try:
            resp = await self.client.post("/api/chat", json=body, timeout=timeout)
        except httpx.ConnectTimeout as e:
            raise ProviderError(Kind.CONNECTION, "could not connect") from e
        except httpx.TimeoutException as e:
            raise ProviderError(Kind.TIMEOUT, f"no answer within {timeout:.1f}s") from e
        except httpx.TransportError as e:
            raise ProviderError(Kind.CONNECTION, "could not connect") from e
        if resp.status_code != 200:
            raise ProviderError(kind_for_status(resp.status_code),
                                f"HTTP {resp.status_code}: {resp.text[:200]}",
                                parse_retry_after(resp.headers))
        try:
            data = resp.json()
            return Completion(
                text=data["message"]["content"],
                finish_reason="length" if data.get("done_reason") == "length" else "stop",
                input_tokens=data.get("prompt_eval_count", 0),
                output_tokens=data.get("eval_count", 0),
            )
        except (ValueError, KeyError, TypeError) as e:
            raise ProviderError(Kind.SERVER, "unreadable response") from e

    async def close(self):
        await self.client.aclose()
