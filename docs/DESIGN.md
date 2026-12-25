# Design notes

Why the gateway works the way it does, file by file.

## Path of one request

`main.py` checks the app's key, validates the request, checks the rate limit, reserves budget, and calls the router. Afterwards it corrects the budget and writes the log.

| File | Job |
|---|---|
| `gateway.yaml` | Models, prices, routes and reliability settings |
| `gateway/main.py` | HTTP endpoints and order of the steps |
| `gateway/schemas.py` | What a valid request looks like |
| `gateway/router.py` | Timeout, retry, fallback |
| `gateway/breaker.py` | Circuit breaker |
| `gateway/providers.py` | Translates to and from Claude, OpenAI and Ollama |
| `gateway/limits.py` | Rate limit and budget in Redis |
| `gateway/store.py` | App keys and request log in SQLite |
| `gateway/admin.py` | Create apps, print the usage report |

## What happens for each kind of error

| Error | Retry? | Use the backup? | Why |
|---|---|---|---|
| Timeout, connection, 5xx, 529 | Yes | Yes | Often gone a moment later |
| 429 with a short `retry-after` | Yes, after that wait | Yes | The provider said when to return |
| 429 with a long `retry-after` | No | Yes | The user should not wait |
| 401, 402, 403, 404, and a 429 that means "out of credit" | No | Yes | Our key, credit or model name is wrong. Trying again won't fix it, but another provider can answer |
| 400 | No | No | The app's request is wrong, so the app should be told |
| The model refuses for safety | No | No | A refusal is an answer. Falling back would shop for a model that says yes |

## Choices worth explaining

**Retries happen in one place.** The Anthropic and OpenAI SDKs also retry by default. With both on, 2 gateway attempts times 3 SDK attempts is 6 calls, and the circuit breaker sees only 2 of them. The SDKs' retries are turned off.

**Two hosted providers.** A second Claude model would help if one model is overloaded, but not if all of Anthropic is down. OpenAI is a separate company with separate servers. The local model is a last resort that needs no internet.

**Fallback is chosen per app.** Routes let each app decide which models it accepts. The compliance RAG accepts OpenAI but not the local model, based on a quality test.

**Random waits (jitter).** If 100 requests fail together and all wait exactly 0.5 seconds, they hit the provider together again. A random wait spreads them out.

**Two time limits.** Each call has its own timeout, and the whole request has a 60 second deadline, so retries and fallbacks can't add up to an endless wait.

**The breaker lets one test request through.** After the cooldown, sending everything at once could knock over a provider that is just recovering. One request tests it while the others keep using the backup.

**The breaker counts failures in a row.** That catches real outages. When only some calls fail, successes keep resetting the count and retries handle it. A failure rate over a time window would react to partial outages too, but has more settings to tune.

**Limits use Lua scripts in Redis.** "Read the count, compare, add one" in separate steps lets two simultaneous requests both take the last slot. Redis runs a script as one step, so that can't happen.

**Sliding window, not fixed minutes.** With fixed minutes, an app could send its full limit at 12:00:59 and again at 12:01:00.

**Reserve, then settle.** The real cost is known only after the answer. Checking only past spending would let many simultaneous requests all pass just under the limit. Reserving the worst case first prevents that. If the gateway crashes in between, the reservation stays until midnight UTC, which errs on the safe side.

**Redis down means no limits, not no service.** The gateway exists to keep apps running. The cost is that budgets are not enforced during a Redis outage, so the provider account should have its own spending cap.

**SQLite for the log.** One gateway writes a few rows per request, and the log can be queried with plain SQL. Several gateway copies would need PostgreSQL.

**Keys are stored as hashes.** A leaked database doesn't leak working keys. Prompts and answers are never saved, because they can hold private data.

**`num_ctx` is set for Ollama.** Past its context size, Ollama cuts the prompt silently. For a RAG app that would drop sources without any error.

## How the failure test works

`bench/fake_providers.py` imitates both providers over HTTP and can be told to fail. The gateway runs as a normal process with the real Anthropic SDK, and only the provider address changes. `bench/run_bench.py` runs four setups through five situations and restarts the gateway each time.

Two settings are shorter than in `gateway.yaml` so the test finishes in minutes: a 2 second timeout instead of 15, and a 5 second cooldown instead of 30. With the real 15 second timeout, hanging calls would cost more without a breaker than the table shows.
