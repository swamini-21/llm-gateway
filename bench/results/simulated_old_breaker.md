# Simulated benchmark results

**These numbers come from simulated providers, not from real models.** They measure the gateway's logic.
"Completed" means the app received an HTTP 200 answer. It does not mean the answer was correct.

- Run 2026-12-25T21:14:50+00:00 on Linux, 4 CPUs, Python 3.12.3, 500 requests per case
- Simulated main provider answers in 50 ms, simulated backup in 150 ms
- Provider timeout 2 s, circuit opens after 5 failures in a row, cooldown 5 s, 2 attempts per provider, 1 gateway worker
- Closed loop: each simulated user sends the next request when the last one is answered

## Full gateway

| Situation | At a time | Completed | p50 | p95 | p99 | Requests/s | Provider calls per request | Retries per request | Fallbacks per request | Detection | Recovery |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Normal operation | 1 | 100.0% (500/500) | 61 ms | 62 ms | 63 ms | 16.4 | 1.00 | 0.00 | 0.00 | did not open | - |
|  | 10 | 100.0% (500/500) | 66 ms | 81 ms | 108 ms | 146.2 | 1.00 | 0.00 | 0.00 | did not open | - |
|  | 25 | 100.0% (500/500) | 133 ms | 231 ms | 362 ms | 165.1 | 1.00 | 0.00 | 0.00 | did not open | - |
| 30% transient failures (529) | 1 | 100.0% (500/500) | 62 ms | 488 ms | 618 ms | 6.3 | 1.36 | 0.26 | 0.27 | 5.12 s | - |
|  | 10 | 100.0% (500/500) | 66 ms | 512 ms | 587 ms | 68.8 | 1.35 | 0.26 | 0.09 | did not open | - |
|  | 25 | 100.0% (500/500) | 166 ms | 197 ms | 419 ms | 140.1 | 1.02 | 0.00 | 0.97 | 0.12 s | 1.60 s |
| Full outage (can't connect) | 1 | 100.0% (500/500) | 161 ms | 164 ms | 578 ms | 5.8 | 1.04 | 0.00 | 1.00 | 0.93 s | 1.19 s |
|  | 10 | 100.0% (500/500) | 163 ms | 169 ms | 436 ms | 58.4 | 1.02 | 0.00 | 1.00 | 0.03 s | 1.14 s |
|  | 25 | 100.0% (500/500) | 166 ms | 196 ms | 617 ms | 136.0 | 1.04 | 0.00 | 1.00 | 0.07 s | 1.04 s |
| Provider timeout (no reply) | 1 | 100.0% (500/500) | 162 ms | 167 ms | 2496 ms | 3.9 | 1.04 | 0.00 | 1.00 | 10.86 s | 1.53 s |
|  | 10 | 100.0% (500/500) | 164 ms | 174 ms | 2444 ms | 46.1 | 1.02 | 0.00 | 1.00 | 2.03 s | 3.27 s |
|  | 25 | 100.0% (500/500) | 170 ms | 405 ms | 2673 ms | 83.4 | 1.05 | 0.00 | 1.00 | 2.05 s | 1.12 s |
| HTTP 429 (retry-after 20 s) | 1 | 100.0% (500/500) | 162 ms | 164 ms | 166 ms | 6.2 | 1.04 | 0.00 | 1.00 | 0.71 s | 0.39 s |
|  | 10 | 100.0% (500/500) | 164 ms | 172 ms | 247 ms | 59.4 | 1.02 | 0.00 | 1.00 | 0.07 s | 1.74 s |
|  | 25 | 100.0% (500/500) | 169 ms | 284 ms | 359 ms | 134.8 | 1.02 | 0.00 | 1.00 | 0.11 s | 1.48 s |
| HTTP 500 | 1 | 100.0% (500/500) | 162 ms | 165 ms | 606 ms | 5.7 | 1.04 | 0.00 | 1.00 | 1.00 s | 4.60 s |
|  | 10 | 100.0% (500/500) | 164 ms | 170 ms | 384 ms | 58.5 | 1.02 | 0.00 | 1.00 | 0.07 s | 1.66 s |
|  | 25 | 100.0% (500/500) | 167 ms | 248 ms | 719 ms | 131.0 | 1.04 | 0.00 | 1.00 | 0.11 s | 1.36 s |

Failed requests while the provider was recovering: 0 of 1386.

## What each safety feature adds (10 at a time)

| Situation | Setup | Completed | p50 | p95 | p99 | Requests/s | Calls to the main provider |
|---|---|---|---|---|---|---|---|
| Normal operation | No protection | 100.0% | 68 ms | 83 ms | 110 ms | 141.1 | 500 |
|  | Retry | 100.0% | 70 ms | 80 ms | 113 ms | 139.2 | 500 |
|  | Retry + fallback | 100.0% | 71 ms | 96 ms | 119 ms | 133.6 | 500 |
|  | Full gateway | 100.0% | 66 ms | 81 ms | 108 ms | 146.2 | 500 |
| 30% transient failures (529) | No protection | 67.8% | 76 ms | 102 ms | 138 ms | 143.9 | 500 |
|  | Retry | 92.0% | 69 ms | 466 ms | 546 ms | 70.3 | 638 |
|  | Retry + fallback | 100.0% | 69 ms | 483 ms | 564 ms | 67.3 | 630 |
|  | Full gateway | 100.0% | 66 ms | 512 ms | 587 ms | 68.8 | 628 |
| Full outage (can't connect) | No protection | 0.0% | 48 ms | 133 ms | 219 ms | 166.7 | 500 |
|  | Retry | 0.0% | 289 ms | 492 ms | 508 ms | 35.4 | 1000 |
|  | Retry + fallback | 100.0% | 416 ms | 648 ms | 662 ms | 23.6 | 1000 |
|  | Full gateway | 100.0% | 163 ms | 169 ms | 436 ms | 58.4 | 10 |
| Provider timeout (no reply) | No protection | 0.0% | 2012 ms | 2021 ms | 2050 ms | 5.0 | 500 |
|  | Retry | 0.0% | 4265 ms | 4490 ms | 4511 ms | 2.3 | 1000 |
|  | Retry + fallback | 100.0% | 4432 ms | 4646 ms | 4663 ms | 2.2 | 1000 |
|  | Full gateway | 100.0% | 164 ms | 174 ms | 2444 ms | 46.1 | 11 |
| HTTP 429 (retry-after 20 s) | No protection | 0.0% | 75 ms | 185 ms | 411 ms | 106.1 | 500 |
|  | Retry | 0.0% | 78 ms | 212 ms | 498 ms | 99.0 | 500 |
|  | Retry + fallback | 100.0% | 176 ms | 234 ms | 272 ms | 53.5 | 500 |
|  | Full gateway | 100.0% | 164 ms | 172 ms | 247 ms | 59.4 | 11 |
| HTTP 500 | No protection | 0.0% | 71 ms | 178 ms | 306 ms | 113.2 | 500 |
|  | Retry | 0.0% | 276 ms | 487 ms | 517 ms | 36.2 | 1000 |
|  | Retry + fallback | 100.0% | 422 ms | 637 ms | 669 ms | 23.4 | 1000 |
|  | Full gateway | 100.0% | 164 ms | 170 ms | 384 ms | 58.5 | 8 |

## Definitions

- **Latency** (p50, p95, p99): time from sending the request to the full response, for all requests, failed ones included.
- **Provider calls**: calls the gateway sent to any provider. **Retries**: second and later calls to the same provider within one request.
- **Fallbacks**: times a request moved on to the next provider, including when the first was skipped because its circuit was open.
- **Detection**: from the first request after the failure starts until the circuit opens.
- **Recovery**: from the moment the provider works again until the circuit closes, with the load still running. Measured once per case. It depends on how much of the cooldown was left, so it varies between runs.
