"""The nightly When I Work timesheet rules. Pure functions: no API, no Discord.

For one New York day:
- Shifts at one location that touch or overlap merge into a block (2-4pm + 4-6pm is one 4h block).
  Shifts with a gap, or at different locations, are separate blocks.
- Each time entry goes to the same-location block it overlaps most; one that overlaps none is unscheduled time.
- "Didn't clock out": an entry with no end time.
- "Over schedule": a block's clocked time is more than 15 minutes above its scheduled time.
  Unscheduled time counts as 0 scheduled minutes. A block with an open entry is reported as open only.
- A block with no entry at its own location is "wrong schedule" when more than 15 minutes were clocked at another
  location during it, else "didn't clock in". Time credited to a wrong-schedule block is not also counted as
  overtime or unscheduled time at the location it was clocked into.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime

from scheduling.time import TZ
from scheduling.wiw import WiwShift, WiwTime

GRACE = timedelta(minutes=15)
CHECK_TIME = time(3, 0)  # New York; when the nightly check looks at the day before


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
    kind: str  # "open", "over", "missed" (didn't clock in) or "wrong" (clocked into another schedule)
    location_id: int
    start: datetime  # the block's start, or the open entry's clock-in
    end: datetime | None = None  # the block's end; None for unscheduled time and open entries
    scheduled: timedelta = timedelta(0)
    worked: timedelta = timedelta(0)
    scheduled_block: bool = True  # False for time clocked with no matching shift
    # The span an adjustment request must overlap to cover this issue: the scheduled block, or for unscheduled
    # time the clocked span.
    window: tuple[datetime, datetime] | None = None
    # For an issue a pending adjustment request covers: the link to the request's card in Discord.
    link: str | None = None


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
    """Attach each entry to the same-location block it overlaps most, or, with no clock-out, the one starting nearest
    its clock-in (its length is unknown); return the entries that fit no block."""
    unscheduled = []
    for entry in sorted(entries, key=lambda e: e.start):
        candidates = [(b, _overlap(entry, b, now)) for b in blocks if b.location_id == entry.location_id]
        candidates = [(b, o) for b, o in candidates if o > timedelta(0)]
        if candidates and entry.end is None:
            min((b for b, _ in candidates), key=lambda b: abs(b.start - entry.start)).entries.append(entry)
        elif candidates:
            max(candidates, key=lambda c: c[1])[0].entries.append(entry)
        else:
            unscheduled.append(entry)
    return unscheduled


def _credited(entry: WiwTime, wrong_blocks: list[Block]) -> timedelta:
    """A closed entry's length, less the time that already counts toward another location's wrong-schedule block."""
    if not entry.end or entry.end <= entry.start:
        return timedelta(0)
    taken = sum((max(_overlap(entry, b, entry.end), timedelta(0)) for b in wrong_blocks
                 if b.location_id != entry.location_id), timedelta(0))
    return max(entry.end - entry.start - taken, timedelta(0))


def _check(location_id, start, end, scheduled, entries, scheduled_block, window, wrong_blocks) -> list[Issue]:
    open_entries = [e for e in entries if e.end is None]
    if open_entries:
        return [Issue("open", e.location_id, e.start, window=window) for e in open_entries]
    worked = sum((_credited(e, wrong_blocks) for e in entries), timedelta(0))
    if worked - scheduled > GRACE:
        return [Issue("over", location_id, start, end, scheduled, worked, scheduled_block, window)]
    return []


def block_day(block: Block, overnight_to_next_day: bool) -> date:
    """The New York day a block is checked under: the day it starts. With `overnight_to_next_day`, a block that is
    not over in time for the next morning's CHECK_TIME run goes to the next day, whose run sees it finished."""
    day = block.start.astimezone(TZ).date()
    morning = datetime.combine(day + timedelta(days=1), CHECK_TIME, tzinfo=TZ)
    return day + timedelta(days=1) if overnight_to_next_day and block.end + GRACE > morning else day


def find_issues(day: date, shifts: list[Shift], times: list[WiwTime], excluded_location_ids: set[int],
                now: datetime, time_off: list[tuple[int, datetime, datetime]] = (),
                overnight_to_next_day: bool = True) -> dict[int, list[Issue]]:
    """Problems per When I Work user id for `day` (New York); people without problems are left out.
    `shifts` and `times` should also hold the day before and after, so that shifts touching at midnight (8p-12a and
    12a-4a) are one block and one clock-in can cover both. A block that is not over yet is not checked.
    A block that overlaps the person's approved time off (`time_off`: user id, start, end) is never "didn't clock in"."""
    lo, hi = day_window(day)
    near_lo, near_hi = lo - timedelta(days=1), hi + timedelta(days=1)
    shifts_by_user, times_by_user = defaultdict(list), defaultdict(list)
    for s in shifts:
        if near_lo <= s.start < near_hi and s.location_id not in excluded_location_ids:
            shifts_by_user[s.user_id].append(s)
    for t in times:
        if near_lo <= t.start < near_hi and t.location_id not in excluded_location_ids:
            times_by_user[t.user_id].append(t)

    issues: dict[int, list[Issue]] = {}
    for user_id in set(times_by_user) | set(shifts_by_user):
        entries = times_by_user.get(user_id, [])
        blocks = build_blocks(shifts_by_user.get(user_id, []))
        unscheduled = assign_entries(blocks, entries, now)
        found, wrong_blocks = [], []
        due = {id(b) for b in blocks if block_day(b, overnight_to_next_day) == day and b.end + GRACE <= now}
        for b in blocks:
            if b.entries:
                continue
            elsewhere = sum((max(_overlap(e, b, now), timedelta(0)) for e in entries
                             if e.location_id != b.location_id), timedelta(0))
            kind = "wrong" if elsewhere > GRACE else "missed"
            if kind == "missed" and any(u == user_id and a < b.end and b.start < z for u, a, z in time_off):
                continue
            if kind == "wrong":
                wrong_blocks.append(b)
            if id(b) in due:
                found.append(Issue(kind, b.location_id, b.start, b.end, b.end - b.start, elsewhere, True,
                                   (b.start, b.end)))
        for b in blocks:
            if b.entries and id(b) in due:
                found += _check(b.location_id, b.start, b.end, b.end - b.start, b.entries, True, (b.start, b.end),
                                wrong_blocks)
        by_location = defaultdict(list)
        for e in unscheduled:
            if lo <= e.start < hi:
                by_location[e.location_id].append(e)
        for location_id, items in by_location.items():
            first = min(e.start for e in items)
            last = max(e.end or e.start for e in items)
            found += _check(location_id, first, None, timedelta(0), items, False, (first, last), wrong_blocks)
        if found:
            issues[user_id] = sorted(found, key=lambda i: i.start)
    return issues


# (category, summary heading, agent phrase), in display order. Agent phrases share one line; "missed" and "wrong" have
# lines of their own (OWN_LINES). "over" is for the summary only: agents are not messaged about it (see to_dm).
CATEGORIES = (
    ("unscheduled", "Clocked in without a scheduled shift", "worked without a scheduled shift"),
    ("open", "Didn't clock out", "have not clocked out"),
    ("over", "Worked more than scheduled", None),
    ("missed", "Didn't clock in", None),
    ("wrong", "Clocked into the wrong schedule", None),
)
REQUEST = ("You can submit a WIW adjustment request in any server channel where you have permission to post by running "
           "**/workflow**")
OWN_LINES = {
    "missed": "You didn't clock in on {date}. " + REQUEST + " if you forgot to clock in.",
    "wrong": "You clocked into the wrong schedule on {date}. " + REQUEST + ".",
}
SUBMITTED = "adjustment submitted"
SUMMARY_ONLY = "summary only"  # nothing the agent is messaged about
# Agents type the shift times on the adjustment form, so allow this much either side when matching.
MATCH_SLACK = timedelta(minutes=30)


def covered(issue: Issue, requests: list[tuple[datetime, datetime]]) -> bool:
    """Whether an adjustment request's shift (start, end) overlaps the issue's shift, give or take MATCH_SLACK."""
    lo, hi = issue.window or (issue.start, issue.end or issue.start)
    return any(start - MATCH_SLACK <= hi and lo <= end + MATCH_SLACK for start, end in requests)
def released(issue: Issue, starts: list[datetime]) -> bool:
    """Whether a "didn't clock in" block was given up through an emergency shift release: a release for a shift
    starting inside the block (or up to MATCH_SLACK before it)."""
    if issue.kind != "missed":
        return False
    lo, hi = issue.window or (issue.start, issue.end or issue.start)
    return any(lo - MATCH_SLACK <= start < hi for start in starts)


DELIVERED = {"DM sent", "would DM", "DM already sent", SUBMITTED, SUMMARY_ONLY}


def category(issue: Issue) -> str:
    if issue.kind in ("open", "missed", "wrong"):
        return issue.kind
    return "over" if issue.scheduled_block else "unscheduled"


def issue_day(issue: Issue) -> date:
    """The New York day the issue's shift starts (for unscheduled time, the clock-in): the date people are shown.
    It is the day before the checked one for a shift that ran past the nightly check (see block_day)."""
    return (issue.window or (issue.start,))[0].astimezone(TZ).date()


def issue_days(issues: list[Issue], key: str) -> list[date]:
    return sorted({issue_day(i) for i in issues if category(i) == key})


def to_dm(issues: list[Issue]) -> list[Issue]:
    """The issues an agent is messaged about: all except working more than scheduled."""
    return [i for i in issues if category(i) != "over"]


def md(day: date) -> str:
    return f"{day.month}/{day.day}"


def day_label(day: date) -> str:
    return f"{day.strftime('%a %b')} {day.day}, {day.year}"


def _title(day: date) -> str:
    return f"**When I Work timesheet check for {day_label(day)}**"


def agent_message(day: date, issues: list[Issue], today: date | None = None) -> str:
    """The agent's DM: one line per shift date for clock-out and hours problems ("yesterday" when it was, else the
    date), and one line each for a missed clock-in and a wrong schedule."""
    lines = [_title(day)]
    for d in sorted({issue_day(i) for i in issues}):
        phrases = [phrase for key, _, phrase in CATEGORIES if phrase and d in issue_days(issues, key)]
        if phrases:
            when = "yesterday" if today and d == today - timedelta(days=1) else f"on {day_label(d)}"
            lines.append(f"- You {' and '.join(phrases)} {when}. {REQUEST}.")
    for key, _, _ in CATEGORIES:
        dates = issue_days(issues, key)
        if key in OWN_LINES and dates:
            lines.append(f"- {OWN_LINES[key].format(date=' and '.join(day_label(d) for d in dates))}")
    return "\n".join(lines)


# The same problems as CATEGORIES, worded for a DM that lists several dates.
DATED_LINES = {
    "unscheduled": "You worked without a scheduled shift on {dates}.",
    "open": "You did not clock out on {dates}.",
    "missed": "You didn't clock in on {dates}. Submit a request for {these} only if you forgot to clock in.",
    "wrong": "You clocked into the wrong schedule on {dates}.",
}


def backfill_message(issues_by_day: dict[date, list[Issue]]) -> str:
    """One DM covering all of a person's days: a line per kind of problem with the dates (m/d) of its shifts."""
    issues = [i for found in issues_by_day.values() for i in found]
    days = sorted({issue_day(i) for i in issues})
    span = md(days[0]) if len(days) == 1 else f"{md(days[0])} – {md(days[-1])}"
    lines = [f"**When I Work timesheet check for {span}**"]
    for key, _, _ in CATEGORIES:
        dates = [md(d) for d in issue_days(issues, key)]
        these = "this shift" if len(dates) == 1 else "these"
        if dates and key in DATED_LINES:
            lines.append(f"- {DATED_LINES[key].format(dates=', '.join(dates), these=these)}")
    return "\n".join(lines) + f"\n{REQUEST}{', one for each date' if len(days) > 1 else ''}."


PENDING = "Pending adjustment"  # heading for issues a request still waiting for review covers


def with_links(text: str, links: list[str | None]) -> str:
    """`text` linked to a request's card; further cards follow as [2], [3]. The <> stops previews."""
    links = list(dict.fromkeys(url for url in links if url))
    if not links:
        return text
    return " ".join([f"[{text}](<{links[0]}>)"] + [f"[{n}](<{url}>)" for n, url in enumerate(links[1:], 2)])


def short_names(full_names):
    """Full name -> first name, adding the last initial where two different people share a first name."""
    full_names = {n.strip() for n in full_names if n and n.strip()}
    firsts = {}
    for name in full_names:
        firsts.setdefault(name.split()[0].lower(), set()).add(name)
    out = {}
    for name in full_names:
        parts = name.split()
        out[name] = parts[0]
        if len(firsts[parts[0].lower()]) > 1 and len(parts) > 1:
            out[name] = f"{parts[0]} {parts[-1][0].upper()}."
    return out


def summary_message(day: date, rows: list[tuple[str, str, list[Issue], list[Issue]]]) -> str:
    """rows: (person name, delivery status, issues still open, issues a pending adjustment request covers).
    A shift that started on another day than `day` has its date after the name."""
    def dated(name, issues):
        dates = sorted({issue_day(i) for i in issues})
        return name if dates == [day] else f"{name} ({', '.join(md(d) for d in dates)})"
    if not rows:
        return f"{_title(day)}\nNobody flagged."
    shown = short_names(r[0] for r in rows)
    rows = [(shown.get(r[0].strip(), r[0]), *r[1:]) for r in rows]
    lines = [_title(day)]
    for key, heading, _ in CATEGORIES:
        found = [(r[0], [i for i in r[2] if category(i) == key]) for r in rows]
        names = sorted({dated(name, issues) for name, issues in found if issues}, key=str.lower)
        if names:
            lines.append(f"- __{heading}__: {', '.join(names)}")
    names = [with_links(dated(r[0], r[3]), [i.link for i in r[3]]) for r in sorted(rows, key=lambda r: r[0].lower()) if r[3]]
    if names:
        lines.append(f"- __{PENDING}__: {', '.join(names)}")
    undelivered = sorted((f"{r[0]} ({r[1]})" for r in rows if r[1] not in DELIVERED), key=str.lower)
    if undelivered:
        lines.append(f"- __Not DMed__: {', '.join(undelivered)}")
    return "\n".join(lines)
