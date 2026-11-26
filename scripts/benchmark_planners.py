"""Benchmark a chat planner against the routing test set and the release gates.

Planners:

* ``legacy``   - the keyword router, run in-process. The baseline.
* ``ollama``   - schema-constrained generation through Ollama ``/api/chat``.
* ``decision`` - one yes/no question per operation through ``/v1/systemone``
  (Kev on Ollama, or Decider Flash behind ``infrastructure/decider-flash``).

Measure release numbers on the dedicated GPU with ``--concurrency 5`` and
normal retrieval traffic running. The first request is a warm-up and is not
timed; run once with ``--no-warm-up`` after an idle period to record cold start.

Usage
-----
    python scripts/benchmark_planners.py --planner legacy
    python scripts/benchmark_planners.py --planner ollama --model qwen3.5:4b-q4_K_M \\
        --url http://localhost:11434 --concurrency 5
    python scripts/benchmark_planners.py --planner decision --model kev-planner \\
        --thresholds thresholds.json --set tuning

Reports go to ``docs/evaluation/routing-<planner>-<set>.{json,md}`` unless
``--output`` names another stem. The exit status is 0 only when every gate passes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ai-service" / "src"))

from arol_ai.evaluators.routing import load_turns, markdown, run_planner, score  # noqa: E402
from arol_ai.graph.edges import classify_intents  # noqa: E402
from arol_ai.graph.operation_routing import legacy_plan  # noqa: E402
from arol_ai.workflows.planner import DecisionPlanner, OllamaPlanner  # noqa: E402

SETS = ROOT / "ai-service" / "evaluations" / "routing"


class LegacyPlanner:
    """The keyword router as a planner. It does not read earlier turns."""

    name = "legacy-keywords"

    def plan(self, message, recent_turns=()):
        return legacy_plan(message, classify_intents(message))


def build_planner(args):
    if args.planner == "legacy":
        return LegacyPlanner()
    if args.planner == "ollama":
        return OllamaPlanner(args.url, args.model, args.timeout)
    thresholds = {}
    if args.thresholds:
        thresholds = json.loads(Path(args.thresholds).read_text(encoding="utf-8"))["thresholds"]
    return DecisionPlanner(args.url, args.model, args.timeout, args.threshold, thresholds)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--planner", choices=["legacy", "ollama", "decision"], required=True)
    parser.add_argument("--model", default="qwen3.5:4b-q4_K_M")
    parser.add_argument("--url", default="http://localhost:11434")
    parser.add_argument("--timeout", type=float, default=1.5)
    parser.add_argument("--threshold", type=float, default=0.8)
    parser.add_argument("--thresholds", help="JSON file: {\"thresholds\": {operation: value}}")
    parser.add_argument("--set", choices=["heldout", "tuning"], default="heldout")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--no-warm-up", action="store_true")
    parser.add_argument("--output", help="Report path stem, without extension.")
    args = parser.parse_args()

    planner = build_planner(args)
    turns = load_turns(SETS / f"{args.set}.jsonl")
    runs = run_planner(planner, turns, concurrency=args.concurrency, warm_up=not args.no_warm_up)
    report = score(turns, runs)
    report["planner"] = planner.name
    report["set"] = args.set
    report["concurrency"] = args.concurrency

    stem = Path(args.output) if args.output else (
        ROOT / "docs" / "evaluation" / f"routing-{args.planner}-{args.set}"
    )
    stem.parent.mkdir(parents=True, exist_ok=True)
    stem.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    stem.with_suffix(".md").write_text(
        markdown(report, title=f"Routing benchmark: {planner.name}", planner=planner.name,
                 test_set=args.set, concurrency=args.concurrency),
        encoding="utf-8",
    )
    print(f"exact match {report['exact_match']:.1%} "
          f"(lower bound {report['exact_match_lower_bound']:.1%}), "
          f"gates {'passed' if report['passed'] else 'not passed'}; wrote {stem}.md")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
