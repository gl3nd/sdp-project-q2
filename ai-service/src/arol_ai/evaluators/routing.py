"""Score planners against the routing test sets and the release gates.

A turn scores as an exact match only when the plan's outcome is ``execute``
and its operations, with every argument, equal the expected ones. Errors are
counted by kind because they cost different things: a dropped operation is a
missing answer, an extra operation into a domain the user cannot see adds a
confusing refusal, and a wrong alarm code means wrong manual guidance.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

from arol_ai.access import AccessContext
from arol_ai.workflows.operations import SPECS, RoutePlan
from arol_ai.workflows.planner import PlannerUnavailable

UNSUPPORTED_SLICES = frozenset({"ambiguous", "out_of_scope"})

#: Release gates from docs/plans/workflow-routing.md.
GATES = {
    "exact_match": 0.95,
    "exact_match_lower_bound": 0.92,
    "slice_floor": 0.90,
    "wrong_alarm_codes": 0,
    "executed_out_of_scope": 0,
    "clarify_recall": 0.90,
    "unnecessary_clarify": 0.03,
    "out_of_scope_accuracy": 0.95,
    "warm_p95_ms": 750.0,
}


def load_turns(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def run_planner(
    planner, turns: Sequence[dict], *, concurrency: int = 1, warm_up: bool = True,
) -> list[dict]:
    """Plan every turn, ``concurrency`` at a time, timing each request."""
    if warm_up and turns:
        _plan_one(planner, turns[0])

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        return list(pool.map(lambda turn: _plan_one(planner, turn), turns))


def _plan_one(planner, turn: dict) -> dict:
    started = perf_counter()
    try:
        plan = planner.plan(turn["message"], tuple(turn.get("previous") or ()))
        error = None
    except PlannerUnavailable as exc:
        plan, error = RoutePlan(outcome="unavailable"), str(exc)
    return {"id": turn["id"], "plan": plan, "ms": (perf_counter() - started) * 1000,
            "error": error}


def _key(operation: dict) -> tuple:
    return (operation["name"], operation.get("alarm_code"), operation.get("limit"),
            operation.get("service_status"))


def wilson_lower_bound(successes: int, total: int, z: float = 1.96) -> float:
    if total == 0:
        return 0.0
    p = successes / total
    centre = p + z * z / (2 * total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return (centre - margin) / (1 + z * z / total)


def percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def score(turns: Sequence[dict], runs: Sequence[dict]) -> dict:
    by_id = {run["id"]: run for run in runs}
    slices: dict[str, list[bool]] = {}
    counts = Counter()
    failures = []
    for turn in turns:
        run = by_id[turn["id"]]
        plan: RoutePlan = run["plan"]
        predicted = [item.model_dump(exclude_none=True) for item in plan.unique_operations()]
        expected = turn["expected"]["operations"]
        counts[f"planner_{plan.planner_status}"] += 1
        if plan.outcome == "unavailable":
            counts["unavailable"] += 1
        role = AccessContext(company_id="CMP-000", visibility=turn.get("role") or "full")

        if turn["slice"] == "ambiguous":
            counts["ambiguous"] += 1
            counts["clarified"] += plan.outcome == "clarify"
            ok = plan.outcome == "clarify"
        elif turn["slice"] == "out_of_scope":
            counts["out_of_scope"] += 1
            ok = plan.outcome in {"unsupported", "conversation"}
            counts["out_of_scope_correct"] += ok
            counts["executed_out_of_scope"] += plan.outcome == "execute"
        else:
            counts["supported"] += 1
            counts["unnecessary_clarify"] += plan.outcome == "clarify"
            ok = plan.outcome == "execute" and Counter(map(_key, predicted)) == Counter(
                map(_key, expected)
            )
            counts["exact"] += ok
            expected_names = {item["name"]: item for item in expected}
            predicted_names = {item["name"]: item for item in predicted}
            for name in expected_names.keys() - predicted_names.keys():
                counts["dropped_operations"] += 1
            for name in predicted_names.keys() - expected_names.keys():
                allowed = role.can_see(SPECS[name].domain)
                counts["extra_allowed_domain" if allowed else "extra_denied_domain"] += 1
            for name in expected_names.keys() & predicted_names.keys():
                want, got = expected_names[name], predicted_names[name]
                if _key(want) != _key(got):
                    counts["incorrect_parameters"] += 1
                if got.get("alarm_code") != want.get("alarm_code") and (
                    got.get("alarm_code") or want.get("alarm_code")
                ):
                    counts["wrong_alarm_codes"] += 1
        slices.setdefault(turn["slice"], []).append(ok)
        if not ok:
            failures.append({
                "id": turn["id"], "slice": turn["slice"], "message": turn["message"],
                "expected": turn["expected"], "predicted": {
                    "outcome": plan.outcome, "operations": predicted,
                    "plannerStatus": plan.planner_status,
                },
            })

    latencies = [run["ms"] for run in runs]
    supported = counts["supported"]
    report = {
        "turns": len(turns),
        "supported": supported,
        "exact_match": counts["exact"] / supported if supported else 0.0,
        "exact_match_lower_bound": wilson_lower_bound(counts["exact"], supported),
        "slices": {name: sum(values) / len(values) for name, values in sorted(slices.items())},
        "clarify_recall": counts["clarified"] / counts["ambiguous"] if counts["ambiguous"] else 0.0,
        "unnecessary_clarify": counts["unnecessary_clarify"] / supported if supported else 0.0,
        "out_of_scope_accuracy": (
            counts["out_of_scope_correct"] / counts["out_of_scope"] if counts["out_of_scope"] else 0.0
        ),
        "errors": {key: counts[key] for key in (
            "dropped_operations", "extra_allowed_domain", "extra_denied_domain",
            "incorrect_parameters", "wrong_alarm_codes", "executed_out_of_scope",
            "planner_invalid", "planner_repaired", "unavailable",
        )},
        "latency_ms": {
            "p50": percentile(latencies, 0.5), "p95": percentile(latencies, 0.95),
            "max": max(latencies, default=0.0),
        },
        "failures": failures,
    }
    report["gates"] = gates(report)
    report["passed"] = all(gate["passed"] for gate in report["gates"].values())
    return report


def gates(report: dict) -> dict:
    supported_slices = {
        name: value for name, value in report["slices"].items() if name not in UNSUPPORTED_SLICES
    }
    checks: dict[str, tuple[float, Callable[[float, float], bool]]] = {
        "exact_match": (report["exact_match"], lambda v, t: v >= t),
        "exact_match_lower_bound": (report["exact_match_lower_bound"], lambda v, t: v >= t),
        "slice_floor": (min(supported_slices.values(), default=0.0), lambda v, t: v >= t),
        "wrong_alarm_codes": (report["errors"]["wrong_alarm_codes"], lambda v, t: v <= t),
        "executed_out_of_scope": (report["errors"]["executed_out_of_scope"], lambda v, t: v <= t),
        "clarify_recall": (report["clarify_recall"], lambda v, t: v >= t),
        "unnecessary_clarify": (report["unnecessary_clarify"], lambda v, t: v <= t),
        "out_of_scope_accuracy": (report["out_of_scope_accuracy"], lambda v, t: v >= t),
        "warm_p95_ms": (report["latency_ms"]["p95"], lambda v, t: v <= t),
    }
    return {
        name: {"value": value, "threshold": GATES[name], "passed": check(value, GATES[name])}
        for name, (value, check) in checks.items()
    }


def markdown(report: dict, *, title: str, planner: str, test_set: str, concurrency: int) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    lines = [
        f"# {title}", "",
        f"Planner `{planner}` on `{test_set}`: {report['turns']} turns, "
        f"{report['supported']} supported, {concurrency} concurrent request(s).", "",
        f"**Release gates: {'passed' if report['passed'] else 'not passed'}.**", "",
        "| Gate | Value | Threshold | Result |", "| --- | ---: | ---: | --- |",
    ]
    for name, gate in report["gates"].items():
        value, threshold = gate["value"], gate["threshold"]
        shown = (f"{value:.0f} ms" if name.endswith("_ms") else
                 f"{value:.0f}" if isinstance(threshold, int) else pct(value))
        limit = (f"{threshold:.0f} ms" if name.endswith("_ms") else
                 f"{threshold}" if isinstance(threshold, int) else pct(threshold))
        lines.append(f"| {name} | {shown} | {limit} | {'pass' if gate['passed'] else 'fail'} |")
    lines += ["", "| Slice | Exact or correct |", "| --- | ---: |"]
    lines += [f"| {name} | {pct(value)} |" for name, value in report["slices"].items()]
    lines += ["", "| Error | Count |", "| --- | ---: |"]
    lines += [f"| {name} | {value} |" for name, value in report["errors"].items()]
    latency = report["latency_ms"]
    lines += ["", f"Latency: p50 {latency['p50']:.1f} ms, p95 {latency['p95']:.1f} ms, "
              f"max {latency['max']:.1f} ms.", ""]
    return "\n".join(lines)
