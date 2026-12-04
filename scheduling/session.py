"""In-progress /addschedule forms, in memory only. One per Discord user; each lasts 15 minutes."""
import time
from dataclasses import dataclass, field
from datetime import date

from scheduling.schedule import FormChoices
from scheduling.time import TimeRange

EXPIRY_SECONDS = 900


@dataclass
class Session:
    discord_user_id: int
    email: str
    wiw_user_id: int
    location_name: str
    created_at: float
    choices: FormChoices | None = None
    custom: dict[str, TimeRange] = field(default_factory=dict)
    dates: dict[str, date] | None = None  # the week shown on the summary; Confirm writes this week
    confirmed: bool = False


_sessions: dict[int, Session] = {}


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else now


def start_session(discord_user_id: int, *, email: str, wiw_user_id: int, location_name: str,
                  now: float | None = None) -> Session:
    session = Session(discord_user_id, email, wiw_user_id, location_name, _now(now))
    _sessions[discord_user_id] = session
    return session


def get_session(discord_user_id: int, now: float | None = None) -> Session | None:
    session = _sessions.get(discord_user_id)
    if session is None:
        return None
    if _now(now) - session.created_at > EXPIRY_SECONDS:
        _sessions.pop(discord_user_id, None)
        return None
    return None if session.confirmed else session


def claim_confirm(discord_user_id: int, now: float | None = None) -> Session | None:
    """The live session, once. No await in here, so two clicks on the event loop cannot both get it."""
    session = get_session(discord_user_id, now)
    if session is not None:
        session.confirmed = True
    return session


def end_session(discord_user_id: int) -> None:
    _sessions.pop(discord_user_id, None)
