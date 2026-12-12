"""The nightly When I Work timesheet rules. Pure functions: no API, no Discord.

For one New York day:
- Shifts at one location that touch or overlap merge into a block (2-4pm + 4-6pm is one 4h block).
  Shifts with a gap, or at different locations, are separate blocks.
- Each time entry goes to the same-location block it overlaps most; one that overlaps none is unscheduled time.
- "Not clocked out": an entry with no end time.
- "Over schedule": a block's clocked time is more than 15 minutes above its scheduled time.
  Unscheduled time counts as 0 scheduled minutes. A block with an open entry is reported as open only.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime

from scheduling.time import TZ
from scheduling.wiw import WiwShift, WiwTime

GRACE = timedelta(minutes=15)


@dataclass(frozen=True)
class Shift:
    user_id: int
    location_id: int
    start: datetime
    end: datetime


@dataclass
class Block:
    location_id: int
    start: datetime
    end: datetime
    entries: list[WiwTime] = field(default_factory=list)


@dataclass(frozen=True)
class Issue:
    kind: str  # "open" or "over"
    location_id: int
    start: datetime  # the block's start, or the open entry's clock-in
    end: datetime | None = None  # the block's end; None for unscheduled time and open entries
    scheduled: timedelta = timedelta(0)
    worked: timedelta = timedelta(0)
    scheduled_block: bool = True  # False for time clocked with no matching shift


def day_window(day: date) -> tuple[datetime, datetime]:
    """Midnight to midnight, New York."""
    lo = datetime.combine(day, time(), tzinfo=TZ)
    return lo, datetime.combine(day + timedelta(days=1), time(), tzinfo=TZ)


def to_shifts(raw: list[WiwShift]) -> list[Shift]:
    shifts = []
    for s in raw:
        try:
            start, end = parsedate_to_datetime(s.start), parsedate_to_datetime(s.end)
        except (TypeError, ValueError):
            continue
        if end > start:
            shifts.append(Shift(s.user_id, s.location_id, start, end))
    return shifts


def build_blocks(shifts: list[Shift]) -> list[Block]:
    """One person's shifts merged per location; shifts that touch or overlap become one block."""
    blocks: list[Block] = []
    by_location = defaultdict(list)
    for s in shifts:
        by_location[s.location_id].append(s)
    for location_id, items in by_location.items():
        current = None
        for s in sorted(items, key=lambda x: x.start):
            if current and s.start <= current.end:
                current.end = max(current.end, s.end)
            else:
                current = Block(location_id, s.start, s.end)
                blocks.append(current)
    return sorted(blocks, key=lambda b: b.start)


def _overlap(entry: WiwTime, block: Block, now: datetime) -> timedelta:
    end = entry.end or max(now, entry.start)
    return min(end, block.end) - max(entry.start, block.start)


def assign_entries(blocks: list[Block], entries: list[WiwTime], now: datetime) -> list[WiwTime]:
    """Attach each entry to its best same-location block; return the entries that fit no block."""
    unscheduled = []
    for entry in sorted(entries, key=lambda e: e.start):
        candidates = [(b, _overlap(entry, b, now)) for b in blocks if b.location_id == entry.location_id]
        candidates = [(b, o) for b, o in candidates if o > timedelta(0)]
        if candidates:
            max(candidates, key=lambda c: c[1])[0].entries.append(entry)
        else:
            unscheduled.append(entry)
    return unscheduled


def _worked(entries: list[WiwTime]) -> timedelta:
    return sum((e.end - e.start for e in entries if e.end and e.end > e.start), timedelta(0))


def _check(location_id, start, end, scheduled, entries, scheduled_block) -> list[Issue]:
    open_entries = [e for e in entries if e.end is None]
    if open_entries:
        return [Issue("open", e.location_id, e.start) for e in open_entries]
    worked = _worked(entries)
    if worked - scheduled > GRACE:
        return [Issue("over", location_id, start, end, scheduled, worked, scheduled_block)]
    return []


def find_issues(day: date, shifts: list[Shift], times: list[WiwTime], excluded_location_ids: set[int],
                now: datetime) -> dict[int, list[Issue]]:
    """Problems per When I Work user id for `day` (New York); people without problems are left out."""
    lo, hi = day_window(day)
    shifts_by_user, times_by_user = defaultdict(list), defaultdict(list)
    for s in shifts:
        if lo <= s.start < hi and s.location_id not in excluded_location_ids:
            shifts_by_user[s.user_id].append(s)
    for t in times:
        if lo <= t.start < hi and t.location_id not in excluded_location_ids:
            times_by_user[t.user_id].append(t)

    issues: dict[int, list[Issue]] = {}
    for user_id, entries in times_by_user.items():
        blocks = build_blocks(shifts_by_user.get(user_id, []))
        unscheduled = assign_entries(blocks, entries, now)
        found = []
        for b in blocks:
            if b.entries:
                found += _check(b.location_id, b.start, b.end, b.end - b.start, b.entries, True)
        by_location = defaultdict(list)
        for e in unscheduled:
            by_location[e.location_id].append(e)
        for location_id, items in by_location.items():
            found += _check(location_id, min(e.start for e in items), None, timedelta(0), items, False)
        if found:
            issues[user_id] = sorted(found, key=lambda i: i.start)
    return issues


def _clock(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%I:%M %p").lstrip("0")


def _duration(td: timedelta) -> str:
    minutes = int(td.total_seconds() // 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def describe(issue: Issue, locations: dict[int, str]) -> str:
    where = locations.get(issue.location_id) or f"location {issue.location_id}"
    if issue.kind == "open":
        return f"Not clocked out: {where}, clocked in at {_clock(issue.start)}."
    over = _duration(issue.worked - issue.scheduled)
    if not issue.scheduled_block:
        return f"Clocked without a scheduled shift: {where}, {_duration(issue.worked)} clocked (+{over})."
    return (f"Over schedule: {where} {_clock(issue.start)}–{_clock(issue.end)}: scheduled {_duration(issue.scheduled)}, "
            f"clocked {_duration(issue.worked)} (+{over}).")


def day_label(day: date) -> str:
    return f"{day.strftime('%a %b')} {day.day}, {day.year}"


def agent_message(day: date, issues: list[Issue], locations: dict[int, str]) -> str:
    lines = [f"**When I Work timesheet check for {day_label(day)}**"]
    lines += [f"• {describe(i, locations)}" for i in issues]
    lines.append("Please check your timesheet in When I Work and ask your team lead if anything needs correcting.")
    return "\n".join(lines)


def summary_message(day: date, rows: list[tuple[str, str, list[Issue]]], locations: dict[int, str]) -> str:
    """rows: (person name, delivery status, issues)."""
    if not rows:
        return f"**When I Work timesheet check for {day_label(day)}**: nobody flagged."
    lines = [f"**When I Work timesheet check for {day_label(day)}**: {len(rows)} flagged"]
    for name, status, issues in sorted(rows, key=lambda r: r[0].lower()):
        lines.append(f"\n**{name}** ({status})")
        lines += [f"• {describe(i, locations)}" for i in issues]
    return "\n".join(lines)
