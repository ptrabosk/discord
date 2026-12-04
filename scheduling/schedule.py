"""Turn the form's choices into the days worked next week."""
from dataclasses import dataclass
from datetime import date

from scheduling.time import WEEKDAYS, TimeRange


@dataclass
class FormChoices:
    first_day: str
    first_range: TimeRange
    same: list[str]
    off: list[str]


def remaining_days(c: FormChoices) -> list[str]:
    """Days that still need their own times: not the first day, not 'same', not off."""
    return [d for d in WEEKDAYS if d != c.first_day and d not in c.same and d not in c.off]


def build_schedule(c: FormChoices, custom: dict[str, TimeRange]) -> dict[str, TimeRange]:
    """Worked days only, in weekday order. Off wins over same; the first day is always worked."""
    schedule = {}
    for d in WEEKDAYS:
        if d == c.first_day:
            schedule[d] = c.first_range
        elif d in c.off:
            continue
        elif d in c.same:
            schedule[d] = c.first_range
        elif d in custom:
            schedule[d] = custom[d]
    return schedule


def _hours(r: TimeRange) -> str:
    def minutes(hhmm: str) -> int:
        h, m = hhmm.split(":")
        return int(h) * 60 + int(m)
    return f"{(minutes(r.end) - minutes(r.start)) / 60:g}h"


def build_summary(schedule: dict[str, TimeRange], dates: dict[str, date], location_name: str,
                  existing_count: int) -> str:
    lines = [f"{dates[d]:%a %d %b}: {r.start}-{r.end} ({_hours(r)})" for d, r in schedule.items()]
    lines.append(f"Schedule: {location_name}")
    if existing_count:
        lines.append(f"Replaces {existing_count} existing {location_name} shift{'s' if existing_count != 1 else ''} "
                     "(other schedules are not touched).")
    return "\n".join(lines)
