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

## What each percentage is out of

There are 24 different questions. The 3 runs repeat the same questions, so they show how much the answers vary. They don't make the test bigger.

| Result | Counted per route | Different questions |
|---|---|---|
| Answers correct, or partly correct | 57 answers to questions that have an answer in the documents | 19 (14 normal, 5 about outdated rules) |
| Said "I don't know" when it should not | 57 answers to those same questions | 19 |
| Citations correct | 52 answers that were not "I don't know" | at most 19 |
| Warned about outdated rules | 15 answers to questions about outdated rules | 5 |
| False warnings | 42 answers to normal questions | 14 |
| Said "I don't know" when it should | 15 answers to questions the documents can't answer | 5 |
