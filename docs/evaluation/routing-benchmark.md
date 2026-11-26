# Chat routing benchmark

How a planner is judged before conversational routing leaves shadow mode. The
plan and its release gates are in `docs/plans/workflow-routing.md`.

## Test sets

`ai-service/evaluations/routing/` holds two sets, built by
`scripts/build_routing_set.py` from disjoint phrasings, topics, alarm codes
and limits:

| Set | Turns | Supported | Use |
| --- | ---: | ---: | --- |
| `heldout.jsonl` | 498 | 441 | Release gates only. Never tune against it. |
| `tuning.jsonl` | 102 | 90 | Prompt revisions and decision thresholds. |

Supported turns fall into five slices: single operation, multiple operations,
exclusions, follow-ups (the argument is only in an earlier turn) and
paraphrases (colloquial wording and typos). Ambiguous turns expect
`clarify`; out-of-scope turns (unrelated requests, write requests, greetings)
expect `unsupported` or `conversation`. Each turn carries a role so that an
extra operation into a domain that role cannot see is counted on its own.

**The turns are synthetic.** They exercise the gates' slices, but they are
written phrasings, not operator traffic. Add real requests from the shadow log
before the pilot decision.

## Running it

```bash
python scripts/benchmark_planners.py --planner legacy
python scripts/benchmark_planners.py --planner ollama --model qwen3.5:4b-q4_K_M \
    --url http://localhost:11434 --concurrency 5
python scripts/benchmark_planners.py --planner decision --model kev-planner --concurrency 5
python scripts/benchmark_planners.py --planner decision --model pplx-decider-flash-v1.3 \
    --url http://localhost:8095 --concurrency 5
```

Release numbers come from the dedicated GPU with `OLLAMA_NUM_PARALLEL=5` and
the embedding model loaded. The first request warms the model and is not
timed; `--no-warm-up` after an idle period records cold start. Calibrate
decision thresholds with `--set tuning` and pass them with `--thresholds`.

## Baseline

The keyword router, run in-process on the held-out set
([report](routing-legacy-heldout.md)):

| Measure | Keyword router |
| --- | ---: |
| Exact operation-and-argument match | 38.1% (lower bound 33.7%) |
| Weakest slice (multiple operations) | 21.7% |
| Ambiguous turns clarified | 0% |
| Out-of-scope turns refused | 33.3% |
| Out-of-scope turns executed | 18 |

The keyword router was built around intents, not operations, so part of this
gap is granularity: it reads "explain alarm AL021" as a diagnosis and "open
orders" as all orders. It also never asks for clarification and cannot read
earlier turns. It is the number a planner has to beat, not a target.

Qwen, Kev and Decider Flash have not been measured yet: each needs its
weights pulled and the dedicated GPU for release figures.
