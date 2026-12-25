"""The adapters against fake HTTP replies, using the real Anthropic SDK and HTTP client."""
import asyncio
import json

import anthropic
import httpx2 as httpx
import openai
import pytest

from gateway.config import load_config
from gateway.providers import AnthropicProvider, Kind, OllamaProvider, OpenAIProvider, ProviderError
from gateway.schemas import ChatRequest

TARGETS = load_config("gateway.yaml").targets
REQ = ChatRequest(messages=[{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}],
                  max_tokens=50)
CLAUDE_OK = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
             "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": "Hello"}],
             "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 3}}
OPENAI_OK = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-6-luna",
             "choices": [{"index": 0, "finish_reason": "stop",
                          "message": {"role": "assistant", "content": "Hello", "refusal": None}}],
             "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}
OLLAMA_OK = {"model": "qwen3.5:4b", "message": {"role": "assistant", "content": "Hello"}, "done": True,
             "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 3}


def call(name, handler):
    transport = httpx.MockTransport(handler)
    if name == "claude-haiku":
        provider = AnthropicProvider(anthropic.AsyncAnthropic(
            api_key="test", max_retries=0, http_client=anthropic.DefaultAsyncHttpxClient(transport=transport)))
    elif name == "gpt-luna":
        provider = OpenAIProvider(openai.AsyncOpenAI(
            api_key="test", max_retries=0, http_client=openai.DefaultAsyncHttpxClient(transport=transport)))
    else:
        provider = OllamaProvider("http://ollama", transport)

    async def run():
        try:
            return await provider.complete(REQ, TARGETS[name], 5)
        finally:
            await provider.close()
    return asyncio.run(run())


def reply(status=200, body=None, headers=None):
    return lambda request: httpx.Response(status, json=body, headers=headers)


def test_claude_request_and_answer():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content), path=request.url.path)
        return httpx.Response(200, json=CLAUDE_OK)

    answer = call("claude-haiku", handler)
    assert (answer.text, answer.finish_reason, answer.input_tokens, answer.output_tokens) == ("Hello", "stop", 12, 3)
    assert seen["path"] == "/v1/messages"
    assert seen["system"] == "Be brief."
    assert seen["messages"] == [{"role": "user", "content": "hi"}]
    assert seen["output_config"] == {"effort": "low"}


def test_openai_request_and_answer():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content), path=request.url.path)
        return httpx.Response(200, json=OPENAI_OK)

    answer = call("gpt-luna", handler)
    assert (answer.text, answer.finish_reason, answer.input_tokens, answer.output_tokens) == ("Hello", "stop", 12, 3)
    assert seen["path"] == "/v1/chat/completions"
    assert [m["role"] for m in seen["messages"]] == ["system", "user"]
    assert seen["max_completion_tokens"] == 50 and seen["reasoning_effort"] == "low"


@pytest.mark.parametrize("type_,code", [("insufficient_quota", None), ("x", "credit_balance_exhausted"),
                                        ("x", "api_key_spend_limit_exceeded")])
def test_openai_out_of_credit_is_not_retried(type_, code):
    body = {"error": {"message": "quota", "type": type_, "code": code}}
    with pytest.raises(ProviderError) as e:
        call("gpt-luna", reply(429, body))
    assert e.value.kind is Kind.CONFIG


def test_openai_refusal_is_an_answer():
    refusal = {"index": 0, "finish_reason": "stop",
               "message": {"role": "assistant", "content": None, "refusal": "I can't help with that."}}
    answer = call("gpt-luna", reply(200, OPENAI_OK | {"choices": [refusal]}))
    assert (answer.finish_reason, answer.text) == ("content_filter", "I can't help with that.")


def test_missing_openai_key_is_a_config_error(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ProviderError) as e:
        asyncio.run(OpenAIProvider().complete(REQ, TARGETS["gpt-luna"], 5))
    assert e.value.kind is Kind.CONFIG


def test_ollama_request_and_answer():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content), path=request.url.path)
        return httpx.Response(200, json=OLLAMA_OK)

    answer = call("local-qwen", handler)
    assert (answer.text, answer.finish_reason, answer.input_tokens, answer.output_tokens) == ("Hello", "stop", 12, 3)
    assert seen["path"] == "/api/chat"
    assert [m["role"] for m in seen["messages"]] == ["system", "user"]
    assert seen["options"] == {"num_predict": 50, "num_ctx": 16384}
    assert seen["think"] is False and seen["stream"] is False


@pytest.mark.parametrize("name", ["claude-haiku", "gpt-luna", "local-qwen"])
@pytest.mark.parametrize("status,kind", [
    (400, Kind.BAD_REQUEST), (401, Kind.CONFIG), (402, Kind.CONFIG), (404, Kind.CONFIG),
    (429, Kind.RATE_LIMIT), (500, Kind.SERVER), (504, Kind.TIMEOUT), (529, Kind.SERVER)])
def test_status_codes(name, status, kind):
    with pytest.raises(ProviderError) as e:
        call(name, reply(status, {"error": {"type": "x", "message": "simulated"}}, {"retry-after": "7"}))
    assert e.value.kind is kind
    assert e.value.retry_after == 7


@pytest.mark.parametrize("name", ["claude-haiku", "gpt-luna", "local-qwen"])
@pytest.mark.parametrize("error,kind", [
    (httpx.ReadTimeout("slow"), Kind.TIMEOUT), (httpx.ConnectError("refused"), Kind.CONNECTION)])
def test_network_errors(name, error, kind):
    def handler(request):
        raise error
    with pytest.raises(ProviderError) as e:
        call(name, handler)
    assert e.value.kind is kind


def test_claude_refusal_is_an_answer_not_a_failure():
    # Falling back here would let a refused prompt shop around for a model that says yes.
    answer = call("claude-haiku", reply(200, CLAUDE_OK | {"stop_reason": "refusal", "content": []}))
    assert answer.finish_reason == "content_filter"


def test_missing_anthropic_key_is_a_config_error(monkeypatch, tmp_path):
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))

    async def run():
        provider = AnthropicProvider()
        try:
            await provider.complete(REQ, TARGETS["claude-haiku"], 5)
        finally:
            await provider.close()
    with pytest.raises(ProviderError) as e:
        asyncio.run(run())
    assert e.value.kind is Kind.CONFIG
