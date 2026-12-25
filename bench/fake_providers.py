"""A stand-in for Claude and Ollama that can be broken on purpose.

It speaks both providers' real HTTP formats, so the gateway runs its normal code (including
the real Anthropic SDK) and only the address is different. The answers are canned.

A full outage is not a mode here: the benchmark stops the whole process, so nothing answers.

With CLAUDE_FORWARD=1, healthy Claude calls go on to the real API. That is used for the live
test: real models, and only the failure is simulated.
"""
import asyncio
import os
import random

import httpx2 as httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

app = FastAPI()
rng = random.Random(42)
MODES = {
    "healthy": "answers after CLAUDE_DELAY_S",
    "flaky": "30% of calls fail with 529",
    "overloaded": "every call fails with 529",
    "server_error": "every call fails with 500",
    "rate_limited": "every call fails with 429 and retry-after: 20",
    "hang": "never replies",
    "some_hang": "30% of calls never get a reply",
}
state = {"mode": "healthy", "claude_calls": 0, "ollama_calls": 0}
FORWARD = os.getenv("CLAUDE_FORWARD") == "1"
CLAUDE_DELAY_S, OLLAMA_DELAY_S = 0.05, 0.15
REAL = httpx.AsyncClient(base_url="https://api.anthropic.com", timeout=60)


def claude_error(status: int, kind: str, headers=None):
    return JSONResponse({"type": "error", "error": {"type": kind, "message": "simulated failure"}},
                        status, headers)


@app.post("/control/{mode}")
async def control(mode: str):
    """Switches the mode. Returns the previous mode and how many calls it received."""
    if mode not in MODES:
        raise HTTPException(404, f"mode must be one of: {', '.join(MODES)}")
    before = dict(state)
    state.update(mode=mode, claude_calls=0, ollama_calls=0)
    return before


@app.post("/claude/v1/messages")
async def claude(request: Request):
    state["claude_calls"] += 1
    mode = state["mode"]
    if mode == "hang" or (mode == "some_hang" and rng.random() < 0.30):
        await asyncio.sleep(30)
    if mode == "overloaded" or (mode == "flaky" and rng.random() < 0.30):
        return claude_error(529, "overloaded_error")
    if mode == "server_error":
        return claude_error(500, "api_error")
    if mode == "rate_limited":
        return claude_error(429, "rate_limit_error", {"retry-after": "20"})
    if FORWARD:
        keep = {k: v for k, v in request.headers.items()
                if k.startswith("anthropic-") or k in ("authorization", "x-api-key", "content-type")}
        real = await REAL.post("/v1/messages", content=await request.body(), headers=keep)
        return Response(real.content, real.status_code, media_type="application/json")
    await asyncio.sleep(CLAUDE_DELAY_S)
    return {"id": "msg_fake", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": "canned answer"}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 20}}


@app.post("/ollama/api/chat")
async def ollama():
    state["ollama_calls"] += 1
    await asyncio.sleep(OLLAMA_DELAY_S)
    return {"model": "qwen3.5:4b", "message": {"role": "assistant", "content": "canned answer"},
            "done": True, "done_reason": "stop", "prompt_eval_count": 100, "eval_count": 20}
