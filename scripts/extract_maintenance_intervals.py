"""Draft the OEM maintenance interval table from the machine manuals.

Due status needs intervals from a known manual revision. The manuals carry no
revision field, so a manual's revision is its content hash: changing the PDF
invalidates its rows. Rows extracted here are a draft - ``reviewed`` stays
``false`` until a person checks every row against the manual, and the AI
service ignores unreviewed rows, so due status stays ``unknown`` until then.

Usage
-----
    python scripts/extract_maintenance_intervals.py            # write the draft
    python scripts/extract_maintenance_intervals.py --check    # verify revisions

``--check`` fails when a manual changed after its rows were written, which is
when the table has to be re-extracted and reviewed again. Existing review
flags are kept for manuals whose content has not changed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ai-service" / "src"))

from arol_ai.agents.maintenance import manual_revision, read_schedule  # noqa: E402

MANUALS = ROOT / "requirements" / "manuals"
TABLE = ROOT / "data" / "maintenance-intervals.json"


def extract(previous: dict) -> dict:
    manuals = {}
    for path in sorted(MANUALS.glob("*_manual_EN.pdf")):
        revision = manual_revision(path)
        kept = previous.get(path.name, {})
        if kept.get("revision") == revision:
            manuals[path.name] = kept
            continue
        serial = path.name.split("_", 1)[0]
        manuals[path.name] = {
            "revision": revision,
            "reviewed": False,
            "intervals": [
                {
                    "taskId": f"{serial}-every-{item['hours']}h",
                    "intervalHours": item["hours"],
                    "page": item["page"],
                    "task": item["task"],
                }
                for item in read_schedule(str(path), path.stat().st_mtime_ns)
            ],
        }
    return {"version": 1, "manuals": manuals}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    previous = json.loads(TABLE.read_text(encoding="utf-8"))["manuals"] if TABLE.exists() else {}
    if args.check:
        stale = [
            path.name for path in sorted(MANUALS.glob("*_manual_EN.pdf"))
            if previous.get(path.name, {}).get("revision") != manual_revision(path)
        ]
        for name in stale:
            print(f"stale or missing: {name}")
        return 1 if stale else 0
    table = extract(previous)
    TABLE.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    reviewed = sum(entry["reviewed"] for entry in table["manuals"].values())
    print(f"wrote {TABLE.relative_to(ROOT)}: {len(table['manuals'])} manuals, {reviewed} reviewed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
