# LLM Gateway with Fallback

One service that sits between my apps and the language models they use. An app sends its question to the gateway. The gateway calls Claude, retries short failures, and switches to OpenAI or a local model when Claude is down. It also gives each app its own key, rate limit and daily budget, and records the cost and speed of every request.

## Key results

### With simulated providers

I broke the main provider on purpose and measured what an app would see. **These numbers come from simulated providers** that answer in 50 ms (main) and 150 ms (backup). They measure the gateway's logic, not real model speed. "Completed" means the app got an HTTP 200 answer, not that the answer was correct.

The test has two parts, 500 requests per case:

| Part | Setups | Situations | Requests at a time | Cases | Requests |
|---|---|---|---|---|---|
| 1. Full gateway | 1 | 6: normal, 30% failures, full outage, no reply, HTTP 429, HTTP 500 | 1, 10 and 25 | 18 | 9,000 |
| 2. Weaker setups, for comparison | 3: no protection, retry only, retry + fallback | the same 6 | 10 | 18 | 9,000 |
| Total | | | | 36 | 18,000 |

At 10 requests at a time:

| Failure | Setup | Completed | p50 | p95 | Calls sent to the broken provider |
|---|---|---|---|---|---|
| 30% of calls fail | No protection | 67.8% | 79 ms | 116 ms | 500 |
|  | Retry + fallback | 100% | 68 ms | 514 ms | 632 |
|  | **Full gateway** | **100%** | 69 ms | 489 ms | 635 |
| Full outage (can't connect) | No protection | 0% | 56 ms | 142 ms | 500 |
|  | Retry + fallback | 100% | 419 ms | 640 ms | 1,000 |
|  | **Full gateway** | **100%** | 166 ms | 177 ms | 16 |
| Provider never replies | No protection | 0% | 2,011 ms | 2,023 ms | 500 |
|  | Retry + fallback | 100% | 4,429 ms | 4,645 ms | 1,000 |
|  | **Full gateway** | **100%** | 167 ms | 178 ms | 11 |
| Provider answers HTTP 429 | No protection | 0% | 57 ms | 152 ms | 500 |
|  | Retry + fallback | 100% | 166 ms | 181 ms | 500 |
|  | **Full gateway** | **100%** | 166 ms | 176 ms | 16 |
| Provider answers HTTP 500 | No protection | 0% | 58 ms | 144 ms | 500 |
|  | Retry + fallback | 100% | 438 ms | 656 ms | 1,000 |
|  | **Full gateway** | **100%** | 169 ms | 186 ms | 16 |

- "Full gateway" is retry, fallback and circuit breaker together. It completed 9,000 of 9,000 requests across the 18 cases of part 1. The weaker setups in part 2 are not in that number, and many of their requests failed.
- **The breaker saves time and calls.** When the provider never replies, the median goes from 4.4 seconds to 0.17, because the gateway stops calling a provider that keeps failing.
- **Detection:** at 10 at a time, the circuit opened 0.26 to 0.30 seconds after the first failing request, or 2.0 seconds when the provider never replies, because calls have to time out first. At 1 at a time that last case took 11 seconds.
- **Recovery:** the main provider was back in use 0.5 to 3.1 seconds after it worked again, with 0 failed requests along the way. This is one measurement per case with a 5 second cooldown. The normal setting is 30 seconds.

**Throughput** of the full gateway, in requests per second:

| Situation | 1 at a time | 10 at a time | 25 at a time |
|---|---|---|---|
| Normal operation | 16.0 | 116.2 | 120.3 |
| 30% of calls fail | 6.4 | 67.3 | 111.2 |
| Full outage (can't connect) | 5.7 | 57.3 | 121.7 |
| Provider never replies | 3.9 | 45.2 | 84.2 |
| Provider answers HTTP 429 | 6.1 | 58.5 | 122.9 |
| Provider answers HTTP 500 | 5.7 | 55.8 | 120.0 |

These numbers are limited by the simulated answer times and by the test machine, which also runs the load generator. They don't show how much traffic the gateway can handle.

All levels of load, p99, retries and fallbacks are in [`simulated.md`](bench/results/simulated.md), and every single latency is in [`simulated.json`](bench/results/simulated.json).

### What the benchmark changed

My first circuit breaker opened after 5 failures in a row. The benchmark showed a flaw: with 30% failures at 25 requests at a time, errors came back faster than answers, five arrived in a row, and the circuit opened although the provider mostly worked. So I changed the rule: it opens when 75% of the last 20 calls failed, and never before 15 calls.

| Simulated, 25 at a time unless noted | First design | 75% rule |
|---|---|---|
| 30% failures: requests the backup had to answer | 486 of 500 | **53 of 500** |
| 30% failures: p50 / p95 | 167 / 197 ms | 106 / 574 ms |
| Normal operation: p50 | 137 ms | 143 ms |
| Normal operation at 10 at a time: p50 | 68 ms | 68 ms |

Medians of 5 runs per version, alternating on the same machine. The price is a longer p95, because more requests are retried on the main provider instead of skipping it.

The 75% rule alone was slow to notice a provider that never replies, because every failed call waits for its timeout. So 5 timeouts also open the circuit, but only if no good answer arrived since those calls began.

| Simulated, provider never replies | 75% rule only | With the timeout rule |
|---|---|---|
| Detection, 1 at a time | 33.1 s | **10.8 s** |
| Detection, 10 at a time | 4.3 s | **2.0 s** |

Medians of 3 runs per version. Normal requests were equally fast with and without the timeout rule. Absolute times differ between tables, because the test machine was slower in some runs. All runs are in [`breaker_comparison.json`](bench/results/breaker_comparison.json).

**The hardest case is a provider that works only partly.** Here 30% of calls never get a reply, at 25 requests at a time. Medians of 3 runs of 500 requests, with the lowest and highest run in brackets:

| Simulated, circuit breaker setup | Completed | Answered by main | Answered by backup | p50 | p95 | p99 | Provider calls | Of which timed out |
|---|---|---|---|---|---|---|---|---|
| No circuit breaker | 100% | 451 | 49 (44-59) | 67 ms | 4,398 ms | 4,594 ms | 712 | 212 |
| 5 failures in a row (first design) | 100% | 58 | 442 (422-443) | 171 ms | 308 ms | 2,593 ms | 525 | 25 |
| 75% rule only | 100% | 88 | 412 (404-427) | 167 ms | 2,174 ms | 2,612 ms | 528 | 28 |
| **75% rule and 5 timeouts (used now)** | 100% | 58 | 442 (36-444) | 167 ms | 2,155 ms | 2,664 ms | 527 | 27 |

- **The tradeoff:** an open circuit sends most requests to the backup, although the main provider would have answered 70% of the calls. In return, far fewer users wait for a timeout, and far fewer calls are made that may be billed for nothing.
- **The current setup is not consistent here.** The circuit opened in 2 of these 3 runs. In the third it stayed closed: the backup answered only 36 requests, but p95 was 4.3 seconds. In 3 earlier runs it opened every time.
- **None of the breaker rules solves this case.** Which side is better depends on the app: one that needs the main model's quality may prefer to wait.

There is no cost column, because the simulated backup stands for the free local model and the token counts are made up. Details are in [`hanging_calls.md`](bench/results/hanging_calls.md).

### With real models

20 short questions, one at a time, on a laptop with an RTX 4060. Only the Claude outage is simulated. Measured on December 24, before the shared circuits, the new budget storage and the failure-rate breaker were added. With today's settings, the circuit would open after about 15 failed calls instead of 5.

| | Claude healthy | Claude down, OpenAI answers | Claude down, local model answers |
|---|---|---|---|
| Questions answered | 20 of 20 | 20 of 20 | 20 of 20 |
| Median time | 0.9 s | 1.3 s | 0.9 s |
| First question | 1.0 s | 2.6 s | 6.6 s (model not loaded yet) |
| Calls to Claude | 20 | 5, then the circuit opened | 5, then the circuit opened |
| Cost of 20 answers | $0.00098 | $0.00049 | $0 |

### Is the backup good enough?

A completed request is not always a good answer. So I also tested answer quality with real models: the locked 24-question test set of my [compliance RAG](https://github.com/swamini-21/compliance-rag), three runs per route. The set was never used for tuning. Claude Sonnet graded the answers.

| | Main route (Claude Haiku 5.5) | Fallback route (OpenAI GPT-6 Luna) |
|---|---|---|
| Answers fully correct | 68.4% (39 of 57) | 61.4% (35 of 57) |
| Answers correct or partly correct | 78.9% | 78.9% |
| Citations correct (the cited text supports the claims) | 88.5% (46 of 52) | 88.5% (46 of 52) |
| Warned about outdated rules | 80% (12 of 15) | 80% (12 of 15), one of them added by the RAG's code check |
| Said "I don't know" when it should | 100% (15 of 15) | 100% (15 of 15) |
| Said "I don't know" when it should not | 8.8% (5 of 57) | 8.8% (5 of 57) |
| Estimated cost of 72 answers | $0.036 | $0.018 |

- **The backup came close to Claude.** The gap is 4 answers of 57 and comes from two questions, so this test is too small to prove that either model is better.
- **24 questions, not 72.** Each question was asked three times per route, so 57 means 19 different questions. The runs show how much answers vary, but they don't make the test bigger. [`quality.md`](bench/results/quality/quality.md) says what each percentage is out of.
- **The rest of the errors are shared.** Every incorrect answer, for both models, was on the same four questions, and in all four the search step had not found the expected source. A stronger backup model would not fix those.

All answers, grades and reasons are in [`review.csv`](bench/results/quality/review.csv). An AI judge gave the grades. The file has empty columns for a person to check them, and no human review has been done yet.

I also tried a small local model, Qwen 3.5 4B, on the RAG's 51 dev questions (one run). It warned about outdated rules only 30% of the time and said "I don't know" when it should only 45% of the time, against 100% for Claude.

So the backup is a choice per app. The compliance RAG uses Claude, then OpenAI, and never the local model. Its code also adds a missing warning, and it tells the user when a backup answered. Details are in the RAG's [evaluation](https://github.com/swamini-21/compliance-rag/blob/main/docs/EVALUATION.md#backup-model-check-llm-gateway).

## How it works

```mermaid
flowchart LR
    A[App] -->|gateway key| K[Check key<br/>and request]
    K --> L[Rate limit in Redis<br/>Budget in SQLite]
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
3. **Circuit breaker.** A model is skipped for 30 seconds when 75% of its last 20 calls failed, or after 5 timeouts with no good answer in between. Then one request tests it. All gateway workers share this through Redis.
4. **Limits.** Each app has a requests-per-minute limit and a daily budget. The most a request could cost is reserved before the call and corrected afterwards. When Redis is down, budgets are still enforced. Each worker then counts requests on its own, so with several workers an app can pass its requests-per-minute limit.
5. **Log and metrics.** Tokens, cost, timing and every attempt are saved and exported to Prometheus. Prompts and answers are not.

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

Several workers on one machine: set `WEB_CONCURRENCY=4` in `.env`. Without Docker, start the gateway with `python -m gateway.serve`.

## When Redis or the database fails

| Failure | What happens |
|---|---|
| Redis is down | Requests are still answered. Budgets work as usual, because they are in SQLite. Each worker counts requests per minute itself, with an equal share of the limit, and keeps its own copy of the circuits |
| Redis stops or returns during traffic | No spending is missed or counted twice |
| The database can't be checked | The request is refused with 503 `limits_unavailable` before any model is called |
| A worker dies while testing a provider | After the provider's timeout plus 2 seconds, another request tests it |

`tests/test_workers.py` checks this with real processes: three workers, 1,000 requests from an app that can afford about 600, and a real Redis that is killed and restarted twice along the way.

## Metrics

`GET /metrics` serves these in Prometheus format. It has no login, so keep the port private (Docker Compose opens it only to this computer).

| Metric | Labels | Meaning |
|---|---|---|
| `gateway_requests_total` | route, status | Requests by HTTP status. Route `none` means refused before the route was known |
| `gateway_request_seconds` | route, status | Histogram of the time from request to response |
| `gateway_errors_total` | code | Error responses by reason, such as `rate_limited` or `budget_exceeded` |
| `gateway_provider_calls_total` | provider, target, outcome | Calls sent to a provider, retries included |
| `gateway_provider_call_seconds` | provider, target | Histogram of the time of one call |
| `gateway_retries_total` | provider, target | Second and later calls to the same target within one request |
| `gateway_fallbacks_total` | route, target | Times a request moved on to this target |
| `gateway_circuit_state` | target, state | 1 for the current state: `closed`, `open` or `half_open` |
| `gateway_circuit_skips_total` | target | Times a target was skipped because its circuit was open |
| `gateway_tokens_total` | target, type | Input and output tokens reported by the provider |
| `gateway_estimated_cost_usd_total` | target | Tokens of answered requests times the prices in `gateway.yaml`. An estimate, not the bill |
| `gateway_unknown_cost_calls_total` | provider, target | Calls to paid models that timed out. The provider may still bill them, and no other number includes their cost |
| `gateway_redis_up` | | 1 if Redis answers |

Keys, app names, prompts and answers are never used as labels.

## Test it

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest                      # free, no API key, never calls a real model
docker compose up -d redis
python -m bench.run_bench --quick     # about 4 minutes, checks that the benchmark runs
python -m bench.run_bench             # the simulated results above, about 24 minutes, free
python -m bench.hanging_calls         # 30% of calls never get a reply, about 4 minutes, free
python -m bench.breaker_settings      # how the circuit settings were chosen, 20 seconds
```

Two tests in `tests/test_workers.py` need a `redis-server` program and are skipped on Windows. GitHub Actions runs them.

These call real models and cost money, so they only run when you start them yourself:

```powershell
python -m bench.live --route hosted              # real Claude and OpenAI, simulated outage, under $0.01
python -m bench.quality --rag PATH_TO_RAG        # locked quality test: shows the plan, sends nothing
```

`python -m bench.review --rag PATH_TO_RAG` puts the saved answers and grades in `review.csv` for a person to check. It sends nothing.

The quality test needs the [compliance RAG](https://github.com/swamini-21/compliance-rag) project and its Python environment. Add `--rehearse` to try it on 2 dev questions, and `--run-locked-test` for the real run.

## Limitations

- Text only. Streaming and tool calls are refused with a clear error.
- The circuit needs 5 timeouts, or about 15 other errors, to notice an outage. With a 15 second timeout and one request at a time, that can take over a minute.
- If 30% of calls never get a reply at 25 at a time, the circuit usually opens although the provider partly works, because the waiting calls pile up and time out together. Then the backup answers most requests (measured above). At 10 at a time it stayed closed.
- Backup answers can be weaker (measured above). Test each app before turning fallback on.
- All workers must run on one machine, because budgets are in SQLite. Several machines would need PostgreSQL.
- When Redis stops, workers can't see each other's requests. With several workers, an app can pass its requests-per-minute limit in that one minute. With one worker it can't.
- The simulated benchmark uses one worker, a fixed answer and short timeouts, and the load generator runs on the same machine. It is not a capacity test.
- Budgets only count costs the gateway can see. A call that times out may still be billed by the provider, but it returns no token count, so it adds $0 to the budget. Real spending can therefore pass a budget. These calls are counted in `gateway_unknown_cost_calls_total` and in the "cost unknown" column of the usage report.
- For production I would compare this with an existing gateway such as LiteLLM. I built the routing myself to understand it.

## Stack

Python 3.12, FastAPI, asyncio, Anthropic and OpenAI SDKs, Ollama, Redis (Lua scripts), SQLite, Prometheus, Docker Compose, pytest, GitHub Actions.
