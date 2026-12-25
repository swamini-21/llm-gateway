# Quality of the main and the fallback route

Real models, 24 questions of the compliance RAG project's test set, 3 runs per route. Run 2026-12-25T22:51:28+00:00.
Graded by claude-sonnet-5-5. The set was not used for tuning.

| | primary (`claude-only`) | fallback (`openai-only`) |
|---|---|---|
| Answers fully correct | 68.4% (39/57, runs 68-68%) | 61.4% (35/57, runs 58-63%) |
| Answers correct or partly correct | 78.9% (45/57, runs 79-79%) | 78.9% (45/57, runs 79-79%) |
| Citations correct (cited text supports the claims) | 88.5% (46/52, runs 83-94%) | 88.5% (46/52, runs 83-94%) |
| Cites an expected page (strict, by rule) | 53.8% (28/52, runs 50-59%) | 48.1% (25/52, runs 41-53%) |
| Warned about outdated rules | 80.0% (12/15, runs 80-80%) | 80.0% (12/15, runs 80-80%) |
| ... of which added by the RAG's code check | 0.0% (0/15, runs 0-0%) | 6.7% (1/15, runs 0-20%) |
| False warnings (lower is better) | 2.4% (1/42, runs 0-7%) | 2.4% (1/42, runs 0-7%) |
| Said "I don't know" when it should | 100.0% (15/15, runs 100-100%) | 100.0% (15/15, runs 100-100%) |
| Said "I don't know" when it should not (lower is better) | 8.8% (5/57, runs 5-11%) | 8.8% (5/57, runs 5-11%) |
| Not graded (judge gave no verdict) | 0.0% (0/72, runs 0-0%) | 0.0% (0/72, runs 0-0%) |
| Estimated cost of the answers | $0.0358 | $0.0178 |

Percentages are the total over all runs, followed by the lowest and highest single run. With this few questions, one answer moves a result by several points.
