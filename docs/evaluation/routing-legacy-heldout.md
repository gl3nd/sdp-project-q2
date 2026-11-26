# Routing benchmark: legacy-keywords

Planner `legacy-keywords` on `heldout`: 498 turns, 441 supported, 1 concurrent request(s).

**Release gates: not passed.**

| Gate | Value | Threshold | Result |
| --- | ---: | ---: | --- |
| exact_match | 38.1% | 95.0% | fail |
| exact_match_lower_bound | 33.7% | 92.0% | fail |
| slice_floor | 21.7% | 90.0% | fail |
| wrong_alarm_codes | 1 | 0 | fail |
| executed_out_of_scope | 18 | 0 | fail |
| clarify_recall | 0.0% | 90.0% | fail |
| unnecessary_clarify | 0.0% | 3.0% | pass |
| out_of_scope_accuracy | 33.3% | 95.0% | fail |
| warm_p95_ms | 0 ms | 750 ms | pass |

| Slice | Exact or correct |
| --- | ---: |
| ambiguous | 0.0% |
| exclusion | 24.3% |
| follow_up | 28.6% |
| multi | 21.7% |
| out_of_scope | 33.3% |
| paraphrase | 48.8% |
| single | 65.3% |

| Error | Count |
| --- | ---: |
| dropped_operations | 286 |
| extra_allowed_domain | 259 |
| extra_denied_domain | 49 |
| incorrect_parameters | 8 |
| wrong_alarm_codes | 1 |
| executed_out_of_scope | 18 |
| planner_invalid | 0 |
| planner_repaired | 0 |
| unavailable | 0 |

Latency: p50 0.2 ms, p95 0.4 ms, max 1.9 ms.
