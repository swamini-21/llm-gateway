# When 30% of calls never get a reply

**These numbers come from simulated providers, not from real models.** "Completed" means the app received an HTTP 200 answer, not that the answer was correct.

- Run 2026-12-25T23:54:44+00:00 on Linux, 4 CPUs, Python 3.12.3, 500 requests per run, 25 at a time, 3 runs per setup, taking turns
- Provider timeout 2 s, cooldown 5 s, 2 attempts per provider, 1 gateway worker
- Medians over the runs. Completed is the total. The brackets show the lowest and highest run

| Circuit breaker | Completed | Answered by main | Answered by backup | p50 | p95 | p99 | Requests/s | Provider calls | Of which timed out | Circuit opened |
|---|---|---|---|---|---|---|---|---|---|---|
| No circuit breaker | 1500/1500 | 451 | 49 (44-59) | 67 ms | 4398 ms | 4594 ms | 21.5 | 712 | 212 | in 0 of 3 runs |
| 5 failures in a row (first design) | 1500/1500 | 58 | 442 (422-443) | 171 ms | 308 ms | 2593 ms | 89.1 | 525 | 25 | in 3 of 3 runs |
| 75% rule only | 1500/1500 | 88 | 412 (404-427) | 167 ms | 2174 ms | 2612 ms | 87 | 528 | 28 | in 3 of 3 runs |
| 75% rule and 5 timeouts (used now) | 1500/1500 | 58 | 442 (36-444) | 167 ms | 2155 ms | 2664 ms | 86.3 | 527 | 27 | in 2 of 3 runs |

No cost is shown, because the simulated backup stands for a free local model and all token counts are made up. With a paid main provider, each timed-out call may still be billed.
