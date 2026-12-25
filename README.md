# LLM Gateway with Fallback

One service that sits between my apps and the language models they use. An app sends its question to the gateway. The gateway calls Claude, retries short failures, and switches to OpenAI or a local model when Claude is down. It also gives each app its own key, rate limit and daily budget, and records the cost and speed of every request.

## Key results

I broke the main provider on purpose and measured what an app would see. 200 requests per case, 10 at a time.

| Failure | Setup | Requests answered | Median time | Calls sent to the broken provider |
|---|---|---|---|---|
| 30% of calls fail | No protection | 65.0% | 63 ms | 200 |
| | Retry | 91.5% | 65 ms | 264 |
| | **Full gateway** | **100%** | 62 ms | 244 |
| Every call fails | No protection | 0% | 42 ms | 200 |
| | Retry + fallback | 100% | 434 ms | 400 |
| | **Full gateway** | **100%** | 160 ms | **10** |
| Provider never replies | No protection | 0% | 2,008 ms | 200 |
| | Retry + fallback | 100% | 4,408 ms | 400 |
| | **Full gateway** | **100%** | 160 ms | **10** |

- "Full gateway" is retry, fallback and circuit breaker together. The breaker is what turns a 4.4 second wait into 0.16 seconds, because it stops calling a provider that keeps failing.
- After the provider recovered, the main model was serving again in 4.5 seconds (5 second cooldown), with 0 failed requests along the way.
- **These runs use simulated providers** that speak the real Claude and Ollama HTTP formats with fixed delays of 50 ms and 150 ms. They measure the gateway's logic, not real model speed. All cases, including rate limiting, are in [`bench/results/simulated.json`](bench/results/simulated.json).

### With real models

20 short questions, one at a time, on a laptop with an RTX 4060. Only the Claude outage is simulated.

| | Claude healthy | Claude down, OpenAI answers | Claude down, local model answers |
|---|---|---|---|
| Questions answered | 20 of 20 | 20 of 20 | 20 of 20 |
| Median time | 0.9 s | 1.3 s | 0.9 s |
| First question | 1.0 s | 2.6 s | 6.6 s (model not loaded yet) |
| Calls to Claude | 20 | 5, then the circuit opened | 5, then the circuit opened |
| Cost of 20 answers | $0.00098 | $0.00049 | $0 |

### Is the backup good enough?

An answer is not always a good answer. I ran the 51 dev questions of my [compliance RAG](https://github.com/swamini-21/compliance-rag) with only each backup model:

| | Claude Haiku 5.5 (3 runs) | OpenAI GPT-6 Luna (1 run) | Local Qwen 3.5 4B (1 run) |
|---|---|---|---|
| Fully correct | 75.0% | 60.0% | 65.0% |
| Warned about rules no longer in effect | 100% | 80% (90% with a code check) | **30%** |
| Said "I don't know" when it should | 100% | 91% | **45%** |

So the backup is a choice per app. The compliance RAG uses Claude, then OpenAI, and never the local model. Its code also adds a missing warning, and it tells the user when a backup answered. Details are in the RAG's [evaluation](https://github.com/swamini-21/compliance-rag/blob/main/docs/EVALUATION.md#backup-model-check-llm-gateway).

## How it works

```mermaid
flowchart LR
    A[App] -->|gateway key| K[Check key<br/>and request]
    K --> L[Rate limit and<br/>budget in Redis]
    L --> B1{Claude circuit<br/>closed?}
    B1 -- yes --> C[Claude Haiku 5.5<br/>timeout + retry]
    B1 -- no, skip --> G
    C -- still failing --> G[OpenAI GPT-6 Luna<br/>same protection]
    G -- still failing --> O[Local Qwen 3.5<br/>through Ollama]
    C -- answer --> S[(Request log<br/>SQLite)]
    G -- answer --> S
    O -- answer --> S
    S --> A
```

1. **Retry.** Timeouts, connection errors, rate limits and server errors are tried once more after a short random wait. If the provider asks for a long wait, the gateway uses the backup right away.
2. **Fallback.** If Claude still fails, the next model in the route answers. The response says which model answered, so an app can tell its users.
3. **Circuit breaker.** After 5 failures in a row, a model is skipped for 30 seconds. Then one request tests it.
4. **Limits.** Each app has a requests-per-minute limit and a daily budget. The most a request could cost is reserved before the call and corrected afterwards.
5. **Log.** Tokens, cost, timing and every attempt are saved. Prompts and answers are not.

The reasons behind each choice are in [docs/DESIGN.md](docs/DESIGN.md).

## Run it

Needs Docker, an Anthropic API key, and at least one backup: an OpenAI API key, or [Ollama](https://ollama.com/download) for the local model.

```powershell
ollama pull qwen3.5:4b
copy .env.example .env      # then add your keys to .env
docker compose up -d --build
docker compose exec gateway python -m gateway.admin create-app my-app --rpm 60 --daily-budget 1.00
```

Send a request with the key it prints:

```powershell
$body = @{ messages = @(@{ role = "user"; content = "What is a routing number?" }) } | ConvertTo-Json -Depth 4
Invoke-RestMethod http://127.0.0.1:8080/v1/chat/completions -Method Post -ContentType application/json -Headers @{ Authorization = "Bearer YOUR_GATEWAY_KEY" } -Body $body | ConvertTo-Json -Depth 6
```

Set `"model"` in the request to choose a route from [`gateway.yaml`](gateway.yaml):

| Route | Order |
|---|---|
| `default` | Claude, OpenAI, local model |
| `hosted` | Claude, OpenAI |
| `claude-only`, `openai-only`, `local-only` | One model, no fallback |

See usage, and the state of each circuit:

```powershell
docker compose exec gateway python -m gateway.admin report --hours 24
Invoke-RestMethod http://127.0.0.1:8080/health
```

## Test it

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest                  # no API key or Redis needed
docker compose up -d redis
python -m bench.run_bench         # the table above, about 6 minutes, free
python -m bench.live --route hosted   # real Claude and OpenAI, simulated outage
```

## Limitations

- Text only. Streaming and tool calls are refused with a clear error.
- Backup answers can be weaker (measured above). Test each app before turning fallback on.
- Circuit state lives in memory, so several gateway copies would each learn about an outage separately. Rate limits and budgets are shared.
- If Redis is down, requests still work but limits are not enforced.
- A call that times out may still be billed by the provider, and the gateway can't see that cost.
- For production I would compare this with an existing gateway such as LiteLLM. I built the routing myself to understand it.

## Stack

Python 3.12, FastAPI, asyncio, Anthropic and OpenAI SDKs, Ollama, Redis (Lua scripts), SQLite, Docker Compose, pytest, GitHub Actions.
