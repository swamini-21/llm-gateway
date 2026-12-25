# Simulated benchmark results

**These numbers come from simulated providers, not from real models.** They measure the gateway's logic.
"Completed" means the app received an HTTP 200 answer. It does not mean the answer was correct.

- Run 2026-12-25T22:03:30+00:00 on Linux, 4 CPUs, Python 3.12.3, 500 requests per case
- Simulated main provider answers in 50 ms, simulated backup in 150 ms
- Provider timeout 2 s, circuit opens when 75% of the last 20 calls failed (at least 15 calls) or after 5 timeouts without a good answer, cooldown 5 s, 2 attempts per provider, 1 gateway worker
- Part 1 (full gateway) was measured again at 2026-12-25T22:59:51+00:00, with the 5-timeouts rule. Part 2 is from the earlier run: the setups in it have no circuit breaker, so the rule doesn't affect them.
- Closed loop: each simulated user sends the next request when the last one is answered

## Full gateway

| Situation | At a time | Completed | p50 | p95 | p99 | Requests/s | Provider calls per request | Retries per request | Fallbacks per request | Detection | Recovery |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Normal operation | 1 | 100.0% (500/500) | 62 ms | 64 ms | 66 ms | 16.0 | 1.00 | 0.00 | 0.00 | did not open | - |
|  | 10 | 100.0% (500/500) | 84 ms | 102 ms | 116 ms | 116.2 | 1.00 | 0.00 | 0.00 | did not open | - |
|  | 25 | 100.0% (500/500) | 187 ms | 310 ms | 520 ms | 120.3 | 1.00 | 0.00 | 0.00 | did not open | - |
| 30% transient failures (529) | 1 | 100.0% (500/500) | 64 ms | 514 ms | 599 ms | 6.4 | 1.42 | 0.31 | 0.11 | did not open | - |
|  | 10 | 100.0% (500/500) | 69 ms | 489 ms | 566 ms | 67.3 | 1.35 | 0.27 | 0.08 | did not open | - |
|  | 25 | 100.0% (500/500) | 115 ms | 576 ms | 700 ms | 111.2 | 1.35 | 0.29 | 0.07 | did not open | - |
| Full outage (can't connect) | 1 | 100.0% (500/500) | 164 ms | 169 ms | 525 ms | 5.7 | 1.06 | 0.01 | 1.00 | 2.96 s | 1.30 s |
|  | 10 | 100.0% (500/500) | 166 ms | 177 ms | 415 ms | 57.3 | 1.03 | 0.01 | 1.00 | 0.26 s | 1.09 s |
|  | 25 | 100.0% (500/500) | 179 ms | 300 ms | 670 ms | 121.7 | 1.05 | 0.00 | 1.00 | 0.10 s | 0.54 s |
| Provider timeout (no reply) | 1 | 100.0% (500/500) | 164 ms | 169 ms | 2532 ms | 3.9 | 1.04 | 0.00 | 1.00 | 10.77 s | 0.56 s |
|  | 10 | 100.0% (500/500) | 167 ms | 178 ms | 2576 ms | 45.2 | 1.02 | 0.00 | 1.00 | 2.03 s | 3.08 s |
|  | 25 | 100.0% (500/500) | 174 ms | 374 ms | 2530 ms | 84.2 | 1.05 | 0.00 | 1.00 | 2.06 s | 1.18 s |
| HTTP 429 (retry-after 20 s) | 1 | 100.0% (500/500) | 164 ms | 169 ms | 173 ms | 6.1 | 1.06 | 0.00 | 1.00 | 2.40 s | 1.69 s |
|  | 10 | 100.0% (500/500) | 166 ms | 176 ms | 277 ms | 58.5 | 1.03 | 0.00 | 1.00 | 0.30 s | 1.84 s |
|  | 25 | 100.0% (500/500) | 184 ms | 319 ms | 404 ms | 122.9 | 1.05 | 0.00 | 1.00 | 0.16 s | 1.17 s |
| HTTP 500 | 1 | 100.0% (500/500) | 164 ms | 171 ms | 532 ms | 5.7 | 1.06 | 0.01 | 1.00 | 2.82 s | 1.07 s |
|  | 10 | 100.0% (500/500) | 169 ms | 186 ms | 450 ms | 55.8 | 1.03 | 0.01 | 1.00 | 0.29 s | 1.43 s |
|  | 25 | 100.0% (500/500) | 183 ms | 325 ms | 684 ms | 120.0 | 1.05 | 0.00 | 1.00 | 0.15 s | 1.06 s |

Failed requests while the provider was recovering: 0 of 905.

## What each safety feature adds (10 at a time)

| Situation | Setup | Completed | p50 | p95 | p99 | Requests/s | Calls to the main provider |
|---|---|---|---|---|---|---|---|
| Normal operation | No protection | 100.0% | 73 ms | 97 ms | 123 ms | 131.2 | 500 |
|  | Retry | 100.0% | 69 ms | 86 ms | 106 ms | 139.3 | 500 |
|  | Retry + fallback | 100.0% | 76 ms | 102 ms | 155 ms | 125.0 | 500 |
|  | Full gateway | 100.0% | 84 ms | 102 ms | 116 ms | 116.2 | 500 |
| 30% transient failures (529) | No protection | 67.8% | 79 ms | 116 ms | 166 ms | 137.5 | 500 |
|  | Retry | 92.6% | 71 ms | 467 ms | 542 ms | 70.7 | 643 |
|  | Retry + fallback | 100.0% | 68 ms | 514 ms | 623 ms | 66.1 | 632 |
|  | Full gateway | 100.0% | 69 ms | 489 ms | 566 ms | 67.3 | 635 |
| Full outage (can't connect) | No protection | 0.0% | 56 ms | 142 ms | 216 ms | 147.2 | 500 |
|  | Retry | 0.0% | 243 ms | 494 ms | 518 ms | 38.1 | 1000 |
|  | Retry + fallback | 100.0% | 419 ms | 640 ms | 658 ms | 23.6 | 1000 |
|  | Full gateway | 100.0% | 166 ms | 177 ms | 415 ms | 57.3 | 16 |
| Provider timeout (no reply) | No protection | 0.0% | 2011 ms | 2023 ms | 2050 ms | 5.0 | 500 |
|  | Retry | 0.0% | 4257 ms | 4493 ms | 4510 ms | 2.3 | 1000 |
|  | Retry + fallback | 100.0% | 4429 ms | 4645 ms | 4658 ms | 2.3 | 1000 |
|  | Full gateway | 100.0% | 167 ms | 178 ms | 2576 ms | 45.2 | 11 |
| HTTP 429 (retry-after 20 s) | No protection | 0.0% | 57 ms | 152 ms | 227 ms | 141.0 | 500 |
|  | Retry | 0.0% | 60 ms | 174 ms | 337 ms | 128.0 | 500 |
|  | Retry + fallback | 100.0% | 166 ms | 181 ms | 282 ms | 58.4 | 500 |
|  | Full gateway | 100.0% | 166 ms | 176 ms | 277 ms | 58.5 | 16 |
| HTTP 500 | No protection | 0.0% | 58 ms | 144 ms | 231 ms | 140.6 | 500 |
|  | Retry | 0.0% | 283 ms | 497 ms | 512 ms | 35.5 | 1000 |
|  | Retry + fallback | 100.0% | 438 ms | 656 ms | 672 ms | 22.6 | 1000 |
|  | Full gateway | 100.0% | 169 ms | 186 ms | 450 ms | 55.8 | 16 |

## Definitions

- **Latency** (p50, p95, p99): time from sending the request to the full response, for all requests, failed ones included.
- **Provider calls**: calls the gateway sent to any provider. **Retries**: second and later calls to the same provider within one request.
- **Fallbacks**: times a request moved on to the next provider, including when the first was skipped because its circuit was open.
- **Detection**: from the first request after the failure starts until the circuit opens.
- **Recovery**: from the moment the provider works again until the circuit closes, with the load still running. Measured once per case. It depends on how much of the cooldown was left, so it varies between runs.
