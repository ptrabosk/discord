"""Turn the form's choices into the days worked next week."""
from dataclasses import dataclass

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
