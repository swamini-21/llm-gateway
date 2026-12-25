"""The adapters against fake HTTP replies, using the real Anthropic SDK and HTTP client."""
import asyncio
import json

import anthropic
import httpx2 as httpx
import pytest

from gateway.config import load_config
from gateway.providers import AnthropicProvider, Kind, OllamaProvider, ProviderError
from gateway.schemas import ChatRequest

TARGETS = load_config("gateway.yaml").targets
REQ = ChatRequest(messages=[{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}],
                  max_tokens=50)
CLAUDE_OK = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
             "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": "Hello"}],
             "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 3}}
OLLAMA_OK = {"model": "qwen3.5:4b", "message": {"role": "assistant", "content": "Hello"}, "done": True,
             "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 3}


def call(name, handler):
    transport = httpx.MockTransport(handler)
    if name == "claude-haiku":
        provider = AnthropicProvider(anthropic.AsyncAnthropic(
            api_key="test", max_retries=0, http_client=anthropic.DefaultAsyncHttpxClient(transport=transport)))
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


@pytest.mark.parametrize("name", ["claude-haiku", "local-qwen"])
@pytest.mark.parametrize("status,kind", [
    (400, Kind.BAD_REQUEST), (401, Kind.CONFIG), (402, Kind.CONFIG), (404, Kind.CONFIG),
    (429, Kind.RATE_LIMIT), (500, Kind.SERVER), (504, Kind.TIMEOUT), (529, Kind.SERVER)])
def test_status_codes(name, status, kind):
    with pytest.raises(ProviderError) as e:
        call(name, reply(status, {"error": {"type": "x", "message": "simulated"}}, {"retry-after": "7"}))
    assert e.value.kind is kind
    assert e.value.retry_after == 7


@pytest.mark.parametrize("name", ["claude-haiku", "local-qwen"])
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
