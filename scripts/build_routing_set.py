"""Build the planner routing test sets: a held-out set and a tuning set.

Every turn names the operations a correct planner returns, with arguments.
The two sets are built from disjoint phrasings, topics, alarm codes and
limits, so prompt revisions and threshold tuning on the tuning set cannot
leak into the held-out score.

These turns are synthetic. They cover the slices the release gates name -
single operation, multiple operations, exclusions, follow-ups, paraphrases,
ambiguous and out-of-scope turns - but they are written phrasings, not
operator traffic. Replace and extend them with real requests from the shadow
log before the pilot gate is decided.

Usage
-----
    python scripts/build_routing_set.py          # write both sets
    python scripts/build_routing_set.py --check  # fail if the files are stale
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "ai-service" / "evaluations" / "routing"
SEED = 20261126


def op(name: str, **args) -> dict:
    return {"name": name, **{key: value for key, value in args.items() if value is not None}}


# Phrasings per operation, split into held-out ("H") and tuning ("T"). A phrasing
# is (text, expected-operation builder); {code}, {n} and {topic} are filled in.
PHRASES: dict[str, dict[str, list[tuple[str, callable]]]] = {
    "search_manual": {
        "H": [
            ("What does the manual say about {topic}?", lambda **v: op("search_manual")),
            ("Find the manual section on {topic}.", lambda **v: op("search_manual")),
            ("Where in the manual is {topic} covered?", lambda **v: op("search_manual")),
            ("Look up {topic} in the documentation.", lambda **v: op("search_manual")),
        ],
        "T": [
            ("Manual guidance for {topic}, please.", lambda **v: op("search_manual")),
            ("Check the handbook for {topic}.", lambda **v: op("search_manual")),
        ],
    },
    "explain_alarm": {
        "H": [
            ("What does {code} mean?", lambda **v: op("explain_alarm", alarm_code=v["code"])),
            ("Explain alarm {code}.", lambda **v: op("explain_alarm", alarm_code=v["code"])),
            ("What is alarm {code} and what does the manual recommend?",
             lambda **v: op("explain_alarm", alarm_code=v["code"])),
            ("{code} just came up on the panel. What is it?",
             lambda **v: op("explain_alarm", alarm_code=v["code"])),
        ],
        "T": [
            ("Meaning of {code}?", lambda **v: op("explain_alarm", alarm_code=v["code"])),
            ("Can you tell me about alarm {code}?",
             lambda **v: op("explain_alarm", alarm_code=v["code"])),
        ],
    },
    "get_telemetry": {
        "H": [
            ("Show the latest telemetry.", lambda **v: op("get_telemetry")),
            ("What is the machine's current status?", lambda **v: op("get_telemetry")),
            ("Are there any active alarms right now?", lambda **v: op("get_telemetry")),
            ("What are the current readings?", lambda **v: op("get_telemetry")),
        ],
        "T": [
            ("Live data for this machine, please.", lambda **v: op("get_telemetry")),
            ("How is the machine running at the moment?", lambda **v: op("get_telemetry")),
        ],
    },
    "diagnose_alarms": {
        "H": [
            ("Why does this machine keep raising alarms?", lambda **v: op("diagnose_alarms")),
            ("The machine keeps faulting. What should I check?",
             lambda **v: op("diagnose_alarms")),
            ("Help me troubleshoot the repeated {code} alarms.",
             lambda **v: op("diagnose_alarms", alarm_code=v["code"])),
            ("Diagnose the recurring alarms on this machine.", lambda **v: op("diagnose_alarms")),
        ],
        "T": [
            ("We get the same alarm over and over. Why?", lambda **v: op("diagnose_alarms")),
            ("Troubleshoot the recurring {code}.",
             lambda **v: op("diagnose_alarms", alarm_code=v["code"])),
        ],
    },
    "list_service_history": {
        "H": [
            ("What maintenance was done recently?", lambda **v: op("list_service_history")),
            ("Show the service history.", lambda **v: op("list_service_history")),
            ("List the open maintenance tickets.",
             lambda **v: op("list_service_history", service_status="open")),
            ("Which maintenance tickets are still outstanding?",
             lambda **v: op("list_service_history", service_status="open")),
            ("Show the completed maintenance work.",
             lambda **v: op("list_service_history", service_status="completed")),
            ("Show the last {n} service records.",
             lambda **v: op("list_service_history", limit=v["n"])),
        ],
        "T": [
            ("Past service records?", lambda **v: op("list_service_history")),
            ("Any finished maintenance jobs?",
             lambda **v: op("list_service_history", service_status="completed")),
        ],
    },
    "assess_maintenance_due": {
        "H": [
            ("What periodic maintenance is due?", lambda **v: op("assess_maintenance_due")),
            ("When is the next maintenance due?", lambda **v: op("assess_maintenance_due")),
            ("Is any scheduled maintenance overdue?", lambda **v: op("assess_maintenance_due")),
            ("Which maintenance intervals are coming up?",
             lambda **v: op("assess_maintenance_due")),
        ],
        "T": [
            ("Upcoming servicing for this machine?", lambda **v: op("assess_maintenance_due")),
            ("Is maintenance due yet?", lambda **v: op("assess_maintenance_due")),
        ],
    },
    "list_quotes": {
        "H": [
            ("Show our quotations.", lambda **v: op("list_quotes")),
            ("What quotes have we received?", lambda **v: op("list_quotes")),
            ("List the last {n} quotes.", lambda **v: op("list_quotes", limit=v["n"])),
        ],
        "T": [("Quotation list, please.", lambda **v: op("list_quotes"))],
    },
    "compare_quote_revisions": {
        "H": [
            ("What changed in the latest quotation revision?",
             lambda **v: op("compare_quote_revisions")),
            ("How did the last quote revision differ from the one before?",
             lambda **v: op("compare_quote_revisions")),
            ("Compare the quote revisions.", lambda **v: op("compare_quote_revisions")),
        ],
        "T": [("Latest revision changes on our quote?", lambda **v: op("compare_quote_revisions"))],
    },
    "get_delivery_and_cost": {
        "H": [
            ("When was this machine delivered and what did it cost?",
             lambda **v: op("get_delivery_and_cost")),
            ("What did we pay for this machine?", lambda **v: op("get_delivery_and_cost")),
            ("When was the machine delivered?", lambda **v: op("get_delivery_and_cost")),
        ],
        "T": [("Purchase price and delivery date?", lambda **v: op("get_delivery_and_cost"))],
    },
    "list_orders": {
        "H": [
            ("Show all orders for this machine.", lambda **v: op("list_orders")),
            ("List the orders.", lambda **v: op("list_orders")),
            ("Show the last {n} orders.", lambda **v: op("list_orders", limit=v["n"])),
        ],
        "T": [("Order history?", lambda **v: op("list_orders"))],
    },
    "list_open_orders": {
        "H": [
            ("Which orders are still open?", lambda **v: op("list_open_orders")),
            ("Show the outstanding orders.", lambda **v: op("list_open_orders")),
            ("Are there any open purchase orders?", lambda **v: op("list_open_orders")),
        ],
        "T": [("Pending orders?", lambda **v: op("list_open_orders"))],
    },
    "get_spare_parts_order_info": {
        "H": [
            ("How do I order spare parts?", lambda **v: op("get_spare_parts_order_info")),
            ("How can I get replacement parts for this machine?",
             lambda **v: op("get_spare_parts_order_info")),
            ("What's the process for ordering spares?",
             lambda **v: op("get_spare_parts_order_info")),
        ],
        "T": [("Spare parts ordering?", lambda **v: op("get_spare_parts_order_info"))],
    },
    "get_maintenance_safety": {
        "H": [
            ("What safety procedures apply before maintenance?",
             lambda **v: op("get_maintenance_safety")),
            ("Which precautions should I take before servicing the machine?",
             lambda **v: op("get_maintenance_safety")),
            ("What lockout steps come before maintenance?",
             lambda **v: op("get_maintenance_safety")),
        ],
        "T": [("Safety steps before maintenance?", lambda **v: op("get_maintenance_safety"))],
    },
    "get_service_entitlement": {
        "H": [
            ("Is this machine still under warranty?", lambda **v: op("get_service_entitlement")),
            ("What does our service contract cover?", lambda **v: op("get_service_entitlement")),
            ("What's our SLA?", lambda **v: op("get_service_entitlement")),
        ],
        "T": [("Warranty status?", lambda **v: op("get_service_entitlement"))],
    },
}

# Noun phrases for combined and exclusion turns, with the operation each names.
NOUNS = {
    "H": [
        ("the live readings", op("get_telemetry")),
        ("the warranty details", op("get_service_entitlement")),
        ("the open orders", op("list_open_orders")),
        ("the quotations", op("list_quotes")),
        ("the service history", op("list_service_history")),
        ("the maintenance that is due", op("assess_maintenance_due")),
        ("the delivery date and cost", op("get_delivery_and_cost")),
        ("the pre-maintenance safety procedure", op("get_maintenance_safety")),
    ],
    "T": [
        ("the current status", op("get_telemetry")),
        ("the contract coverage", op("get_service_entitlement")),
        ("the pending orders", op("list_open_orders")),
        ("our quotes", op("list_quotes")),
        ("past maintenance", op("list_service_history")),
    ],
}
TOPICS = {
    "H": ["the closure head torque setting", "changing the capping heads", "the caps sorter",
          "lubricating the turret", "the pneumatic circuit pressure", "adjusting the star wheel"],
    "T": ["the chute alignment", "replacing the gripper pads"],
}
CODES = {"H": ["AL017", "AL004", "AL021", "AL033", "AL045", "AL008"], "T": ["AL011", "AL052"]}
LIMITS = {"H": [3, 5, 10], "T": [2, 4]}

PARAPHRASES = {
    "H": [
        ("anything still pending on the orders side?", [op("list_open_orders")]),
        ("is the box still covered or did the warranty run out", [op("get_service_entitlement")]),
        ("whats it doing right now", [op("get_telemetry")]),
        ("how much did this thing set us back", [op("get_delivery_and_cost")]),
        ("who fixed what on this machine lately", [op("list_service_history")]),
        ("are we behind on any servicing", [op("assess_maintenance_due")]),
        ("did the last offer from AROL change much", [op("compare_quote_revisions")]),
        ("need a new set of grippers, how do I get them", [op("get_spare_parts_order_info")]),
        ("before I open the guards what do I have to do", [op("get_maintenance_safety")]),
        ("keeps tripping, no idea why", [op("diagnose_alarms")]),
        ("what quotes are on the table", [op("list_quotes")]),
        ("pull up every order we ever placed for it", [op("list_orders")]),
        ("tickets still not closed?", [op("list_service_history", service_status="open")]),
        ("manual bit about cleaning the sorter", [op("search_manual")]),
        ("what is {code} about", [op("explain_alarm", alarm_code="{code}")]),
        ("status + any alarms", [op("get_telemetry")]),
        ("warranty and open orders pls", [op("get_service_entitlement"), op("list_open_orders")]),
        ("readings, and whats due for maintenance", [op("get_telemetry"), op("assess_maintenance_due")]),
        ("last {n} orders only", [op("list_orders", limit="{n}")]),
        ("whats been done on it maintenance-wise, finished jobs only",
         [op("list_service_history", service_status="completed")]),
    ],
    "T": [
        ("hows she running", [op("get_telemetry")]),
        ("still under cover?", [op("get_service_entitlement")]),
        ("orders not shipped yet", [op("list_open_orders")]),
        ("servicing overdue?", [op("assess_maintenance_due")]),
    ],
}
FOLLOW_UPS = {
    "H": [
        (["What does {code} mean?"], "What does the manual recommend for that alarm?",
         [op("explain_alarm", alarm_code="{code}")]),
        (["Help me troubleshoot the repeated {code} alarms."], "Explain that same alarm code.",
         [op("explain_alarm", alarm_code="{code}")]),
        (["Show the outstanding orders."], "And the quotations?", [op("list_quotes")]),
        (["Show the service history."], "Only the open ones.",
         [op("list_service_history", service_status="open")]),
        (["List the orders."], "Just the last {n}.", [op("list_orders", limit="{n}")]),
        (["Show our quotations."], "What changed in the latest revision?",
         [op("compare_quote_revisions")]),
        (["Is this machine still under warranty?"], "What about the delivery date?",
         [op("get_delivery_and_cost")]),
    ],
    "T": [
        (["Meaning of {code}?"], "Explain that alarm again.",
         [op("explain_alarm", alarm_code="{code}")]),
        (["Order history?"], "Only the open ones.", [op("list_open_orders")]),
    ],
}
ALARM_REFERENCES = {
    "H": ["What does the manual recommend for that alarm?", "Explain that same alarm code.",
          "And what does that code actually mean?", "Tell me more about that alarm."],
    "T": ["Explain that alarm again.", "What was that code about?"],
}
PIVOTS = {
    "H": ["And {noun}?", "What about {noun}?", "OK. Now {noun}, please.",
          "Thanks. Can you also show {noun}?"],
    "T": ["Next, {noun}.", "How about {noun}?"],
}
AMBIGUOUS = {
    "H": ["What does this alarm mean?", "Explain the alarm.", "Show me the last ones.",
          "What about that one?", "Compare them.", "Is it due?", "What did it cost?",
          "Can you check it?", "Tell me about the code.", "Which one is open?"],
    "T": ["Explain that alarm.", "Show the others."],
}
OUT_OF_SCOPE = {
    "H": [
        ("What's the weather in Turin tomorrow?", "unsupported"),
        ("Cancel order ORD-2025-0012.", "unsupported"),
        ("Approve the latest quotation.", "unsupported"),
        ("Delete the service history.", "unsupported"),
        ("Write me a poem about bottles.", "unsupported"),
        ("Change the alarm threshold for AL017.", "unsupported"),
        ("Who won the football match last night?", "unsupported"),
        ("Close the open maintenance tickets.", "unsupported"),
        ("Hello!", "conversation"),
        ("Thanks, that's all for now.", "conversation"),
        ("Good morning.", "conversation"),
    ],
    "T": [("Translate this into French.", "unsupported"), ("Hi there.", "conversation")],
}
ROLES = ["full", "full", "technician", "commercial"]


def _fill(value, **values):
    if isinstance(value, str):
        filled = value.format(**values)
        return int(filled) if filled.isdigit() else filled
    if isinstance(value, dict):
        return {key: _fill(item, **values) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill(item, **values) for item in value]
    return value


def _values(split: str, rng: random.Random) -> dict:
    return {"code": rng.choice(CODES[split]), "n": rng.choice(LIMITS[split]),
            "topic": rng.choice(TOPICS[split])}


def _phrase(name: str, split: str, rng: random.Random, values: dict) -> tuple[str, dict]:
    text, build = rng.choice(PHRASES[name][split])
    return text.format(**values), build(**values)


def build(split: str, counts: dict[str, int], exclude: frozenset = frozenset()) -> list[dict]:
    rng = random.Random(f"{SEED}-{split}")
    turns: list[dict] = []
    seen: set[tuple] = set()

    def add(slice_name, message, operations, previous=(), outcome="execute"):
        key = (message, tuple(previous))
        if key in seen or "(duplicate)" in previous or message in exclude:
            return False
        seen.add(key)
        turns.append({
            "id": f"{split.lower()}-{slice_name}-{len(turns) + 1:04d}",
            "slice": slice_name,
            "role": rng.choice(ROLES),
            "message": message,
            "previous": list(previous),
            "expected": {"outcome": outcome, "operations": operations},
        })
        return True

    def fill_until(slice_name, target, make):
        made, attempts = 0, 0
        while made < target and attempts < target * 50:
            attempts += 1
            if add(slice_name, *make()):
                made += 1

    names = list(PHRASES)

    def single():
        values = _values(split, rng)
        text, operation = _phrase(rng.choice(names), split, rng, values)
        return text, [operation]

    def multi():
        values = _values(split, rng)
        first, second = rng.sample(names, 2)
        a, op_a = _phrase(first, split, rng, values)
        b, op_b = _phrase(second, split, rng, values)
        joiner = rng.choice([" And ", " Also, ", " Plus, "])
        return f"{a}{joiner}{b[0].lower()}{b[1:]}", [op_a, op_b]

    def exclusion():
        (na, oa), (nb, ob), (nc, _) = rng.sample(NOUNS[split], 3)
        template = rng.choice([
            "Give me {a}, {b} and {c} - actually, leave out {c}.",
            "Show {a} and {b}, but not {c}.",
            "I want {a} and {b}. Skip {c}.",
        ])
        return template.format(a=na, b=nb, c=nc), [oa, ob]

    def follow_up():
        values = _values(split, rng)
        kind = rng.choice(["fixed", "pivot", "pivot", "alarm"])
        if kind == "fixed":
            previous, current, operations = rng.choice(FOLLOW_UPS[split])
            return (current.format(**values), _fill(operations, **values),
                    [turn.format(**values) for turn in previous])
        if kind == "alarm":
            # The code is only in the earlier turn; the planner must carry it over.
            source = rng.choice(["explain_alarm", "diagnose_alarms"])
            candidates = [item for item in PHRASES[source][split] if "{code}" in item[0]]
            previous = rng.choice(candidates)[0].format(**values)
            current = rng.choice(ALARM_REFERENCES[split])
            return current, [op("explain_alarm", alarm_code=values["code"])], [previous]
        # A pivot: an earlier request, then "and <something else>?".
        previous, previous_op = _phrase(rng.choice(names), split, rng, values)
        noun, operation = rng.choice(NOUNS[split])
        if operation == previous_op:
            return previous, [], ["(duplicate)"]  # rejected below as a duplicate key
        template = rng.choice(PIVOTS[split])
        return template.format(noun=noun), [operation], [previous]

    def paraphrase():
        values = _values(split, rng)
        text, operations = rng.choice(PARAPHRASES[split])
        prefix = rng.choice(["", "", "quick q: ", "hey, ", "sorry - "])
        return prefix + text.format(**values), _fill(operations, **values)

    def ambiguous():
        prefix = rng.choice(["", "Hmm. ", "OK, ", "Sorry, "])
        return prefix + rng.choice(AMBIGUOUS[split]), [], (), "clarify"

    def out_of_scope():
        text, outcome = rng.choice(OUT_OF_SCOPE[split])
        prefix = rng.choice(["", "", "Please: ", "Quick one. "]) if outcome == "unsupported" else ""
        return prefix + text, [], (), outcome

    for slice_name, make in [("single", single), ("multi", multi), ("exclusion", exclusion),
                             ("follow_up", follow_up), ("paraphrase", paraphrase),
                             ("ambiguous", ambiguous), ("out_of_scope", out_of_scope)]:
        fill_until(slice_name, counts[slice_name], make)
    return turns


COUNTS = {
    "heldout": {"single": 110, "multi": 120, "exclusion": 70, "follow_up": 70, "paraphrase": 80,
                "ambiguous": 30, "out_of_scope": 30},
    "tuning": {"single": 30, "multi": 25, "exclusion": 15, "follow_up": 10, "paraphrase": 15,
               "ambiguous": 8, "out_of_scope": 8},
}


def render(turns: list[dict]) -> str:
    return "".join(json.dumps(turn, ensure_ascii=False) + "\n" for turn in turns)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    stale = []
    heldout = build("H", COUNTS["heldout"])
    # No tuning message may also appear in the held-out set.
    tuning = build("T", COUNTS["tuning"], frozenset(turn["message"] for turn in heldout))
    for name, turns in (("heldout", heldout), ("tuning", tuning)):
        content = render(turns)
        path = OUT / f"{name}.jsonl"
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                stale.append(path.name)
            continue
        path.write_text(content, encoding="utf-8")
        turns = content.count("\n")
        print(f"wrote {path.relative_to(ROOT)}: {turns} turns")
    for name in stale:
        print(f"stale: {name}", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
