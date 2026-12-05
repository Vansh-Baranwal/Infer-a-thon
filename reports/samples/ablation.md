| Metric | With SIE | --no-sie |
|---|---|---|
| Pass rate (all 5 gates green) | 100% | 100% |
| First-attempt pass rate | 100% | 67% |
| Mean verification attempts | 1.0 | 1.3 |
| Impact precision (files) | 0.80 | 0.52 |
| Impact recall (files) | 0.61 | 0.36 |
| LLM input tokens / run | 5,646 | 99,112 |
| LLM output tokens / run | 2,465 | 3,215 |
| LLM cost / run (list price) | $0.0270 | $0.1728 |
| SIE calls / run | 17 | 0 |
| SIE credits / run | 63.0 | 0.0 |
| End-to-end latency / run | 73.9 s | 78.5 s |
| Planning phase / run | 18.8 s | 26.3 s |

| Case | Mode | Status | Attempts | Precision | Recall | LLM in/out | Seconds |
|---|---|---|---|---|---|---|---|
| 1 | sie | COMPLETE | 1 | 0.67 | 0.55 | 5,867/4,793 | 108 |
| 1 | no-sie | COMPLETE | 1 | 0.50 | 0.36 | 74,434/3,997 | 94 |
| 2 | sie | COMPLETE | 1 | 0.90 | 0.82 | 6,013/1,591 | 67 |
| 2 | no-sie | COMPLETE | 2 | 0.50 | 0.36 | 148,931/4,156 | 102 |
| 3 | sie | COMPLETE | 1 | 0.83 | 0.46 | 5,057/1,012 | 46 |
| 3 | no-sie | COMPLETE | 1 | 0.57 | 0.36 | 73,971/1,491 | 39 |

LLM: `gemini/gemini-4-hydrogen`; cost uses litellm's list price for that model.