"""Machine-specific maintenance intervals with auditable, bounded hour estimates."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import fitz
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from arol_ai.config import platform_today
from arol_ai.graph.state import Evidence


class OemInterval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    manual_revision: str = Field(min_length=1)
    interval_hours: float = Field(gt=0, allow_inf_nan=False)
    page: int = Field(ge=1)


class OperatingHours(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    counter_id: str = Field(min_length=1)
    hours: float = Field(ge=0, allow_inf_nan=False)
    recorded_at: AwareDatetime


class TaskCompletion(OperatingHours):
    task_id: str = Field(min_length=1)
    verified: bool


class IntervalTask(BaseModel):
    """One reviewed row of a manual's interval table."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1, alias="taskId")
    interval_hours: float = Field(gt=0, allow_inf_nan=False, alias="intervalHours")
    page: int = Field(ge=1)
    task: str = ""


@dataclass(frozen=True)
class IntervalDue:
    interval: OemInterval
    status: str
    reason: str
    task: str = ""
    hours_since: float | None = None


def evaluate_interval(
    interval: OemInterval,
    current: OperatingHours | None,
    completions: list[TaskCompletion],
    *,
    current_revision: str,
    now: datetime,
    stale_after: timedelta,
) -> str:
    return explain_interval(
        interval, current, completions,
        current_revision=current_revision, now=now, stale_after=stale_after,
    ).status


def explain_interval(
    interval: OemInterval,
    current: OperatingHours | None,
    completions: list[TaskCompletion],
    *,
    current_revision: str,
    now: datetime,
    stale_after: timedelta,
    task: str = "",
) -> IntervalDue:
    """Due status of one interval, and why when it cannot be decided.

    Due status is definitive only with all three inputs: the interval from the
    manual revision the machine carries, a fresh operating-hours reading, and
    a verified completion of this task on the same counter.
    """
    def unknown(reason: str) -> IntervalDue:
        return IntervalDue(interval, "unknown", reason, task)

    if interval.manual_revision != current_revision:
        return unknown("the interval table is for a different manual revision")
    if current is None:
        return unknown("no operating-hours counter reading is available")
    if not timedelta(0) <= now - current.recorded_at <= stale_after:
        return unknown("the operating-hours reading is stale")
    matching = [
        completion for completion in completions
        if completion.verified and completion.task_id == interval.task_id
        and completion.recorded_at <= current.recorded_at
    ]
    if not matching:
        return unknown("no verified completion of this task is recorded")
    latest = max(matching, key=lambda completion: completion.recorded_at)
    if latest.counter_id != current.counter_id:
        return unknown("the last completion was recorded on a different counter")
    if latest.hours > current.hours:
        return unknown("the counter reads lower than at the last completion")
    since = current.hours - latest.hours
    status = "due" if since >= interval.interval_hours else "not_due"
    return IntervalDue(
        interval, status,
        f"{since:.1f} h on counter {current.counter_id} since the verified completion of "
        f"{latest.recorded_at.date().isoformat()}",
        task, since,
    )


def manual_revision(path: Path) -> str:
    """A manual's revision is its content: any change invalidates reviewed rows."""
    digest = sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return f"sha256:{digest.hexdigest()}"


def reviewed_intervals(table_path: Path | None, manual_name: str) -> tuple[str | None, list[IntervalTask]]:
    """The reviewed interval rows for one manual, with the revision they belong to.

    Rows extracted from a PDF are a draft until a person checks them against
    the manual. An unreviewed or missing table yields no rows, so due status
    stays unknown rather than resting on an unchecked regex.
    """
    if table_path is None:
        return None, []
    try:
        table = json.loads(table_path.read_text(encoding="utf-8"))
        entry = table["manuals"][manual_name]
    except (OSError, KeyError, TypeError, ValueError):
        return None, []
    if entry.get("reviewed") is not True:
        return entry.get("revision"), []
    return entry.get("revision"), [IntervalTask.model_validate(row) for row in entry["intervals"]]


def due_statuses(
    table_path: Path | None,
    manual_path: Path,
    current: OperatingHours | None,
    completions: list[TaskCompletion],
    *,
    now: datetime,
    stale_after: timedelta,
) -> tuple[list[IntervalDue], str | None]:
    """Strict due status for every reviewed interval, or why there is none."""
    table_revision, rows = reviewed_intervals(table_path, manual_path.name)
    if not rows:
        return [], (
            "no reviewed OEM interval table exists for this manual" if table_revision is None
            else "the OEM interval table for this manual has not been reviewed"
        )
    current_revision = manual_revision(manual_path)
    return [
        explain_interval(
            OemInterval(
                task_id=row.task_id, manual_revision=table_revision or "",
                interval_hours=row.interval_hours, page=row.page,
            ),
            current, completions,
            current_revision=current_revision, now=now, stale_after=stale_after, task=row.task,
        )
        for row in rows
    ], None


def maintenance_due_requested(query: str) -> bool:
    return bool(
        re.search(r"\b(maintenance|service)\b", query, re.I)
        and re.search(r"\b(due|periodic|next|overdue|when)\b", query, re.I)
    )


@lru_cache(maxsize=32)
def read_schedule(path: str, modified: int) -> tuple[dict, ...]:
    """Extract actual interval sections, excluding the table of contents."""
    intervals = {}
    with fitz.open(path) as document:
        for index, page in enumerate(document):
            text = page.get_text()
            if text.count("....") > 2 or re.search(r"(?:\.\s*){8}", text):
                continue
            matches = list(
                re.finditer(
                    r"\bEVERY\s+([\d, ]+)\s+(?:(?:WORKING|OPERATING)\s+)?HOURS\b", text, re.I
                )
            )
            for i, match in enumerate(matches):
                hours = int(re.sub(r"\D", "", match.group(1)))
                end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
                passage = text[match.start() : end].strip()
                if re.match(r"\s*(?:or\b|[.*])", text[match.end() : end], re.I):
                    continue
                if len(passage) < 80 or hours in intervals:
                    continue
                lines = [line.strip() for line in text[match.end() : end].splitlines()]
                lines = [
                    line
                    for line in lines
                    if line
                    and line
                    not in {
                        "OPERATION",
                        "AIM",
                        "NOTES",
                        "NOTE",
                        "PURPOSE",
                        "LUBRICATION POINTS",
                        "DESCRIPTION",
                        "lubrication",
                    }
                    and not re.fullmatch(r"[\d.]+", line)
                ]
                if not lines:
                    continue
                action = next(
                    (
                        i
                        for i, line in enumerate(lines)
                        if re.match(
                            r"(?:check|clean|lubricat|overhaul|replace|air pressure|pneumatic|container|closure|head|electric)",  # noqa: E501 - one regex reads worse split across concatenation
                            line,
                            re.I,
                        )
                    ),
                    None,
                )
                if action is None:
                    continue
                lines = lines[action:]
                task = re.split(r"(?<=\.)\s", " ".join(lines), maxsplit=1)[0]
                intervals[hours] = dict(
                    hours=hours, page=index + 1, task=task[:220], excerpt=passage[:1600]
                )
    return tuple(intervals[key] for key in sorted(intervals))


def assess_maintenance(
    manual_path: Path,
    manual_url: str,
    rows: list[dict],
    tickets: list,
    *,
    due: list[IntervalDue] | None = None,
    due_unavailable: str | None = None,
) -> tuple[list[str], list[Evidence]]:
    schedule = read_schedule(str(manual_path), manual_path.stat().st_mtime_ns)
    today = platform_today().isoformat()
    # Each dataset row describes ONE hour. Uptime is productive fraction, not
    # machine age or a lifetime service-hour counter. Never count future rows.
    rows = sorted(
        (row for row in rows if str(row.get("timestamp", ""))[:10] < today),
        key=lambda row: row.get("timestamp", ""),
    )
    productive = sum(
        max(0, min(100, float(row.get("uptimePercentage") or 0))) / 100 for row in rows
    )
    scheduled = [t for t in tickets if t.ticket_type == "Scheduled maintenance"]
    last = max((t.created_date for t in scheduled if t.created_date), default=None)
    bullets = [
        f"Reference date: {today}.",
        f"Observed productive hours: {productive:.1f} h = sum(uptimePercentage / 100) across {len(rows)} hourly snapshots.",  # noqa: E501 - one regex reads worse split across concatenation
    ]
    if rows:
        bullets.append(f"Observation window: {rows[0]['timestamp']} to {rows[-1]['timestamp']}.")
    if last:
        bullets.append(
            f"Last scheduled maintenance ticket: {last}. This is its creation date, not proof that every maintenance task was completed."  # noqa: E501 - one regex reads worse split across concatenation
        )
    decided = {
        item.interval.interval_hours: item for item in due or [] if item.status != "unknown"
    }
    if decided:
        bullets.append(
            "Due status below comes from the reviewed OEM interval table, the operating-hours "
            "counter and verified task completions."
        )
    else:
        reasons = sorted({item.reason for item in due or []} | (
            {due_unavailable} if due_unavailable else set()
        ))
        bullets.append(
            "Definitive due status: unknown"
            + (f" - {'; '.join(reasons)}." if reasons else ".")
            + " The figures below are observations, not a due date."
        )
        bullets.append(
            "The dataset has no lifetime hour meter or task-specific completion log. Productive "
            "hours are a lower-bound working-hour estimate; do not reset every interval from a "
            "generic ticket."
        )
    evidence = []
    for item in schedule:
        hours = item["hours"]
        strict = decided.get(hours)
        if strict is not None:
            status = (
                f"{'Due' if strict.status == 'due' else 'Not due'}: {strict.reason}."
            )
        elif not rows:
            status = "Due status unknown: telemetry history is unavailable."
        elif productive >= hours:
            status = f"Threshold reached in the observed window ({productive:.1f} >= {hours} h). Due status is unknown. Verify the last task completion."  # noqa: E501 - one regex reads worse split across concatenation
        else:
            status = f"{hours - productive:.1f} productive hours remain to the first observed-window threshold; lifetime due status is unknown."  # noqa: E501 - one regex reads worse split across concatenation
        bullets.append(
            f"Every {hours} working hours: tasks include {item['task']} {status} See manual PDF page {item['page']} for the complete interval task list."  # noqa: E501 - one regex reads worse split across concatenation
        )
        evidence.append(
            Evidence(
                source="manual",
                title=f"Maintenance every {hours} working hours",
                excerpt=item["excerpt"],
                page=item["page"],
                source_uri=manual_url,
                confidence=1.0,
                section="Scheduled maintenance",
            )
        )
    if not schedule:
        bullets.append(
            "No unambiguous hourly schedule was extracted. Consult the machine manual before deciding what is due."
        )
    bullets.append(
        "A calendar due date requires the actual operating schedule and the last completion of "
        "each task; neither is recorded. Qualified maintenance personnel must follow the cited "
        "isolation and safety procedures."
    )
    return bullets, evidence
