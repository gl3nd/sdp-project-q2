from collections import Counter
from pathlib import Path

import pytest

from arol_ai.evaluators.routing import (
    UNSUPPORTED_SLICES,
    load_turns,
    run_planner,
    score,
    wilson_lower_bound,
)
from arol_ai.workflows.operations import OperationRequest, RoutePlan, operation_plan

SETS = Path(__file__).resolve().parents[1] / "evaluations" / "routing"


@pytest.fixture(scope="module")
def heldout():
    return load_turns(SETS / "heldout.jsonl")


class Oracle:
    """Returns the expected plan, optionally with one kind of mistake."""

    name = "oracle"

    def __init__(self, turns, mistake=None):
        # Follow-ups repeat a message with different history, so both are the key.
        self.expected = {
            (turn["message"], tuple(turn["previous"])): turn["expected"] for turn in turns
        }
        self.mistake = mistake

    def plan(self, message, recent_turns=()):
        expected = self.expected[(message, tuple(recent_turns))]
        operations = [OperationRequest(**item) for item in expected["operations"]]
        if self.mistake == "drop" and len(operations) > 1:
            operations = operations[:1]
        if self.mistake == "wrong_code":
            operations = [
                item.model_copy(update={"alarm_code": "AL999"}) if item.alarm_code else item
                for item in operations
            ]
        if expected["outcome"] == "execute":
            return operation_plan(*operations)
        return RoutePlan(outcome=expected["outcome"])


def test_held_out_set_meets_the_planned_size_and_slices(heldout):
    slices = Counter(turn["slice"] for turn in heldout)
    supported = sum(count for name, count in slices.items() if name not in UNSUPPORTED_SLICES)
    assert supported >= 400
    assert {"single", "multi", "exclusion", "follow_up", "paraphrase", "ambiguous",
            "out_of_scope"} <= set(slices)


def test_sets_are_valid_and_disjoint(heldout):
    tuning = load_turns(SETS / "tuning.jsonl")
    assert not {turn["message"] for turn in heldout} & {turn["message"] for turn in tuning}
    for turn in heldout + tuning:
        for item in turn["expected"]["operations"]:
            OperationRequest(**item)
        assert bool(turn["expected"]["operations"]) == (turn["expected"]["outcome"] == "execute")


def test_a_correct_planner_passes_every_quality_gate(heldout):
    report = score(heldout, run_planner(Oracle(heldout), heldout, concurrency=4))
    assert report["exact_match"] == 1.0
    assert report["passed"], {k: v for k, v in report["gates"].items() if not v["passed"]}


def test_dropped_operations_and_wrong_codes_are_counted(heldout):
    dropped = score(heldout, run_planner(Oracle(heldout, "drop"), heldout))
    assert dropped["errors"]["dropped_operations"] > 0
    assert not dropped["gates"]["slice_floor"]["passed"]
    wrong = score(heldout, run_planner(Oracle(heldout, "wrong_code"), heldout))
    assert wrong["errors"]["wrong_alarm_codes"] > 0
    assert not wrong["gates"]["wrong_alarm_codes"]["passed"]


def test_wilson_bound_is_wider_on_small_sets():
    assert wilson_lower_bound(143, 150) == pytest.approx(0.907, abs=0.002)
    assert wilson_lower_bound(381, 400) > wilson_lower_bound(143, 150)
