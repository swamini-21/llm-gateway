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
| `gateway/breaker.py` | Circuit breaker rules, in memory |
| `gateway/shared_breaker.py` | The same rules shared by all workers through Redis |
| `gateway/shared.py` | Redis connection, and what to do when it fails |
| `gateway/providers.py` | Translates to and from Claude, OpenAI and Ollama |
| `gateway/limits.py` | Rate limit in Redis, with a backup count in memory |
| `gateway/store.py` | App keys, daily budgets and request log in SQLite |
| `gateway/metrics.py` | Numbers for Prometheus |
| `gateway/serve.py` | Starts the gateway with one or more workers |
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

**The breaker uses a failure rate.** It opens when at least 75% of the last 20 calls failed, and only after at least 15 calls. The first design opened after 5 failures in a row. The benchmark showed why that is wrong under load: errors come back faster than answers, so several can arrive in a row while the provider mostly works. With 30% failures at 25 requests at a time, the circuit opened at once and the backup did nearly all the work.

`bench/breaker_settings.py` compares settings with a small model of that load:

| Setting (remember / at least / failed) | Opens by accident at 30% failures, 1 / 10 / 25 at a time | Failed calls before it opens in an outage |
|---|---|---|
| 5 failures in a row (first design) | 69% / 33% / 100% of loads | 5 |
| 20 / 10 / 60% | 57% / 39% / 37% | 12 |
| 20 / 10 / 80% | 0% / 0% / 21% | 16 |
| **20 / 15 / 75%** | **1% / 1% / 0%** | **15** |
| 30 / 15 / 70% | 0% / 0% / 0% | 21 |

The price is slower detection: about 15 failed calls instead of 5.

**Timeouts have their own rule.** Waiting for 15 calls is too slow when each one waits for the full timeout, so 5 timeouts open the circuit too. Counting timeouts "in a row" would bring back the old flaw: calls that start together also time out together. So a timeout counts only if no good answer arrived since that call began. An answer in the meantime proves that the provider works, and it sets the count back to zero.

**Redis steps are Lua scripts.** "Read the count, compare, add one" in separate steps lets two simultaneous requests both take the last slot. Redis runs a script as one step, so that can't happen.

**Sliding window, not fixed minutes.** With fixed minutes, an app could send its full limit at 12:00:59 and again at 12:01:00.

**Reserve, then settle.** The real cost is known only after the answer. Checking only past spending would let many simultaneous requests all pass just under the limit. Reserving the worst case first prevents that. If the gateway crashes in between, the reservation stays until midnight UTC, which errs on the safe side. The reservation counts one token per byte of input, which can't be too low in any language.

**Money in the database, rates in Redis.** Every cost the gateway can see must be counted exactly once, also after a restart, so budgets live in SQLite next to the app keys. Every request already needs SQLite to check its key, so this adds no new way to fail. An earlier version kept budgets in Redis and ignored them when Redis was down. A second copy to fall back on would have to be merged when Redis returns, and that is where money gets counted twice or missed. Rate counts change on every request and may be off by a few, which is what Redis is good at.

**SQLite for budgets and the log.** The budget check and the reservation are one SQL statement, so two workers can't both see room for the last cent. This works for several workers on one machine. Several machines would need PostgreSQL.

**A timed-out call has an unknown cost, not a zero cost.** The provider may have done the work and may bill it, but no token count comes back. The gateway doesn't guess a price. The budget counts $0 for the call, and `gateway_unknown_cost_calls_total` counts how often this happened, so the gap is visible. Compare with the provider's bill when that number grows. Charging the full reservation instead would be stricter, but a provider that hangs would then use up an app's budget without giving one answer. Timeouts of the free local model are left out, because their cost is known: nothing.

## When something fails

| What fails | Rate limits | Budgets | Circuits | Requests |
|---|---|---|---|---|
| Redis | Each worker uses its own count and an equal share of the limit | Not affected | Each worker carries on from its copy of the last state | Answered |
| Redis stops or returns during a request | No fresh limit for the requests a worker served itself. With several workers, an app can pass its limit in that one minute, because they can't see each other's requests | Not affected | At worst a few extra calls to a broken provider | Answered |
| Database | - | Can't be checked | Not affected | Refused with 503 `limits_unavailable` |
| Database, after the model answered | - | The full reservation stays counted | Not affected | Answered |
| A worker, while testing a provider | - | Its reservations stay until midnight UTC | The test's lease runs out and another request tests | The dead worker's requests fail |

**Why not refuse everything when Redis is down?** The gateway exists to keep apps running. Refusing requests while Claude is healthy would make a helper service the cause of an outage. Refusing is right only when continuing could overspend, and that is when the budget can't be checked.

**A dead Redis is left alone for one second.** Each request makes a few Redis calls. If Redis hangs, waiting 0.25 seconds for each would slow every request down.

**Shares are rounded down.** With a limit of 10 and 3 workers, each worker allows 3 while Redis is down. The smallest share is 1, so with more workers than the limit, an app could pass its limit slightly. A worker that already served more than its share waits for its window to clear.

**The circuit's test call has a lease.** If the worker that tests a provider dies, nobody would report the result and the provider would stay switched off forever. The lease is the provider's timeout plus 2 seconds. A live test call can't take longer, so the lease runs out only when the worker is gone.

**Workers use Redis's clock for circuits.** Clocks on different processes or machines can disagree. One clock can't.

## Metrics

**Labels are only names from `gateway.yaml`, HTTP statuses and fixed words from the code.** A caller can't create a label, so nothing private can leak and the number of series stays small. An unknown route is counted as `none`. App names are left out too. Cost per app is in the `report` command.

**Workers count into files.** Each worker is its own process, so a plain counter would show only the worker that answered the scrape. `prometheus-client` keeps the counts in a folder and `/metrics` adds them up. `gateway/serve.py` makes a fresh folder at every start, so counts start at zero after a restart, which Prometheus expects.

**Keys are stored as hashes.** A leaked database doesn't leak working keys. Prompts and answers are never saved, because they can hold private data.

**`num_ctx` is set for Ollama.** Past its context size, Ollama cuts the prompt silently. For a RAG app that would drop sources without any error.

## How the simulated benchmark works

`bench/fake_providers.py` imitates Claude and Ollama over HTTP and can be told to fail. The gateway runs as a normal process with the real Anthropic SDK, and only the provider address changes. For the full outage the fake Claude process is stopped, so connections are refused. Each case starts a new gateway with closed circuits.

Retries, fallbacks and provider calls come from the gateway's own log. The benchmark compares them with the number of calls the fake provider received, and stops if they differ (not possible for the full outage, where nothing is there to count).

Two settings are shorter than in `gateway.yaml` so the test finishes in minutes: a 2 second timeout instead of 15, and a 5 second cooldown instead of 30. With the real settings, hanging calls cost more until the circuit opens, and recovery can take up to about 30 seconds plus one test call.

The benchmarks use Redis database 15. Circuits are shared through Redis, so in the same database a simulated outage would open the circuits of a gateway you are really using.

## How the quality test works

`bench/quality.py` asks the locked 24-question test set of the compliance RAG project three times per route, `claude-only` and `openai-only`. Search results are computed once, so both routes see the same sources. The answers pass through the RAG's own code, including its check that adds a missing warning.

- **Answer correct:** Claude Sonnet compares it with the verified reference answer, using the prompt from the RAG project.
- **Citation correct:** Sonnet reads each cited source and judges if it supports the claims. No citation, or a source the model wasn't shown, is wrong by rule. The table also shows a strict count without a judge: did it cite a page we expected?
- **Outdated-rule warning** and **"I don't know"** are checked by rule.

`bench/review.py` puts every answer next to its grade in a CSV. The judge's columns come after the empty human columns, so a reviewer can grade first and compare afterwards. It refuses to overwrite a file that has human grades in it.

The set is only for measuring. Every answer is saved once and never asked again, so nobody can repeat a run until the numbers look better. If the set is missing or changed, the script says so and stops.
