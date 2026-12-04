"""Time rules for the weekly schedule form. All times are New York local; DST comes from zoneinfo."""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from email.utils import format_datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri")
EARLIEST = "09:00"
LATEST = "21:00"
MAX_MINUTES = 10 * 60


@dataclass(frozen=True)
class TimeRange:
    start: str  # normalized HH:MM
    end: str


def _minutes(text: str) -> int | None:
    """Minutes since midnight for H:MM or HH:MM (00:00-23:59), else None."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if not m:
        return None
    h, mins = int(m[1]), int(m[2])
    return h * 60 + mins if h < 24 and mins < 60 else None


def _fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_time_range(start: str, end: str) -> TimeRange | str:
    """A valid shift range, or the error message to show the agent."""
    s, e = _minutes(start), _minutes(end)
    if s is None or e is None:
        return "Times must be 24-hour HH:MM, for example 09:00 and 17:00."
    if s < _minutes(EARLIEST) or e > _minutes(LATEST):
        return f"Shifts must start at {EARLIEST} or later and end by {LATEST}."
    if e <= s:
        return "The end time must be after the start time."
    if e - s > MAX_MINUTES:
        return "A shift can be at most 10 hours long."
    return TimeRange(_fmt(s), _fmt(e))


def parse_range_text(text: str) -> TimeRange | str:
    """Parse "09:00-17:00" (spaces allowed) into a valid range, or an error message."""
    parts = text.replace(" ", "").split("-")
    if len(parts) != 2:
        return "Enter times as HH:MM-HH:MM, for example 09:00-17:00."
    return parse_time_range(*parts)


def next_week_dates(now: datetime) -> dict[str, date]:
    """Monday-Friday of the week after the one containing `now` in New York."""
    today = now.astimezone(TZ).date()
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=1)
    return {day: monday + timedelta(days=i) for i, day in enumerate(WEEKDAYS)}


def wiw_timestamps(day: date, r: TimeRange) -> tuple[str, str]:
    """RFC 2822 start and end in New York local time, with that day's UTC offset."""
    def stamp(hhmm: str) -> str:
        return format_datetime(datetime.combine(day, time.fromisoformat(hhmm), tzinfo=TZ))
    return stamp(r.start), stamp(r.end)
