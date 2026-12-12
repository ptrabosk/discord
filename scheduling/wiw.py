"""When I Work v2 calls for the weekly schedule form.

Auth follows the flow proven in offsight-operations (services/shared/wheniwork-client.js):
POST https://api.login.wheniwork.com/login with W-Key and {email, password} -> token;
GET /2/login -> users[0].id; every /2 call then sends `Authorization: Bearer <token>` and `W-UserId`.
Shifts: GET /2/shifts?start&end&user_id&unpublished, POST /2/shifts, DELETE /2/shifts/{id};
times are RFC 2822 strings (start_time / end_time).
The nightly timesheet check (bot/wiw_checks.py) also reads /2/users, /2/locations, /2/shifts and /2/times, read-only.
A time entry still clocked in comes back with end_time null and length 0.
"""
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime

import aiohttp

from scheduling.config import SchedulingConfig
from scheduling.time import TZ

log = logging.getLogger(__name__)

LOGIN_URL = "https://api.login.wheniwork.com/login"
API_URL = "https://api.wheniwork.com"
TIMEOUT = aiohttp.ClientTimeout(total=30)


@dataclass(frozen=True)
class WiwShift:
    id: int
    user_id: int
    location_id: int
    start: str
    end: str


@dataclass(frozen=True)
class WiwUser:
    id: int
    location_ids: frozenset[int]  # the schedules (locations) the user is on in When I Work

    def works_at(self, location_id: int) -> bool:
        return location_id in self.location_ids


@dataclass(frozen=True)
class WiwPerson:
    id: int
    email: str
    name: str


@dataclass(frozen=True)
class WiwTime:
    id: int
    user_id: int
    location_id: int
    start: datetime
    end: datetime | None  # None while the person is still clocked in


class WiwError(Exception):
    pass


def _parse(text) -> datetime | None:
    try:
        return parsedate_to_datetime(text) if text else None
    except (TypeError, ValueError):
        return None


def _shift(raw: dict) -> WiwShift:
    return WiwShift(
        id=int(raw["id"]),
        user_id=int(raw.get("user_id") or 0),
        location_id=int(raw.get("location_id") or 0),
        start=raw.get("start_time", ""),
        end=raw.get("end_time", ""),
    )


class WiwClient:
    def __init__(self, config: SchedulingConfig):
        self.config = config
        self._token: str | None = None
        self._account_user_id: int | None = None

    async def _login(self, session: aiohttp.ClientSession) -> None:
        async with session.post(
            LOGIN_URL,
            headers={"W-Key": self.config.wiw_api_key},
            json={"email": self.config.wiw_email, "password": self.config.wiw_password},
        ) as res:
            if res.status != 200:
                raise WiwError(f"When I Work login failed ({res.status})")
            data = await res.json()
        token = data.get("token") or (data.get("person") or {}).get("token") or (data.get("user") or {}).get("token")
        if not token:
            raise WiwError("When I Work login returned no token")
        async with session.get(f"{API_URL}/2/login", headers={"Authorization": f"Bearer {token}"}) as res:
            if res.status != 200:
                raise WiwError(f"When I Work account lookup failed ({res.status})")
            users = (await res.json()).get("users") or []
        if not users:
            raise WiwError("When I Work login has no account users")
        self._token, self._account_user_id = token, int(users[0]["id"])

    async def _request(self, method: str, path: str, *, params=None, json=None) -> dict:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
            for attempt in (1, 2):
                if self._token is None:
                    await self._login(session)
                headers = {"Authorization": f"Bearer {self._token}", "W-UserId": str(self._account_user_id)}
                async with session.request(method, API_URL + path, params=params, json=json, headers=headers) as res:
                    if res.status == 401 and attempt == 1:
                        self._token = None
                        continue
                    if res.status >= 300:
                        text = (await res.text())[:300]
                        raise WiwError(f"When I Work {method} {path} failed ({res.status}): {text}")
                    return await res.json(content_type=None) or {}
        raise WiwError(f"When I Work {method} {path} kept returning 401")

    async def find_user(self, email: str) -> WiwUser | None:
        wanted = email.strip().lower()
        data = await self._request("GET", "/2/users")
        for user in data.get("users") or []:
            if str(user.get("email") or "").strip().lower() == wanted:
                return WiwUser(int(user["id"]), frozenset(int(x) for x in user.get("locations") or []))
        return None

    async def list_people(self) -> dict[int, WiwPerson]:
        data = await self._request("GET", "/2/users")
        people = {}
        for user in data.get("users") or []:
            first = user.get("first_name") or user.get("firstname") or ""
            last = user.get("last_name") or user.get("lastname") or ""
            name = f"{str(first).strip()} {str(last).strip()}".strip()
            people[int(user["id"])] = WiwPerson(int(user["id"]), str(user.get("email") or "").strip().lower(), name)
        return people

    async def list_locations(self) -> dict[int, str]:
        data = await self._request("GET", "/2/locations")
        return {int(loc["id"]): str(loc.get("name") or "") for loc in data.get("locations") or [] if not loc.get("is_deleted")}

    async def list_all_shifts(self, lo: datetime, hi: datetime) -> list[WiwShift]:
        """Every person's published shifts in the window; open (unassigned) shifts are left out."""
        data = await self._request("GET", "/2/shifts", params={"start": lo.isoformat(), "end": hi.isoformat()})
        return [_shift(raw) for raw in data.get("shifts") or []
                if raw.get("published", True) and not raw.get("is_open") and raw.get("user_id")]

    async def list_times(self, lo: datetime, hi: datetime) -> list[WiwTime]:
        """Time entries overlapping the window. Entries whose start cannot be read are skipped."""
        data = await self._request("GET", "/2/times", params={"start": lo.isoformat(), "end": hi.isoformat()})
        times = []
        for raw in data.get("times") or []:
            start = _parse(raw.get("start_time"))
            if start is None or not raw.get("user_id"):
                continue
            times.append(WiwTime(int(raw["id"]), int(raw["user_id"]), int(raw.get("location_id") or 0),
                                 start, _parse(raw.get("end_time"))))
        return times

    async def list_time_off(self, lo: datetime, hi: datetime) -> list[tuple[int, datetime, datetime]]:
        """Approved time off overlapping the window, as (user id, start, end). Requests in any other status (pending,
        canceled, declined, expired) are left out; status 2 is "accepted" in the When I Work API."""
        data = await self._request("GET", "/2/requests", params={"start": lo.isoformat(), "end": hi.isoformat()})
        out = []
        for raw in data.get("requests") or []:
            start, end = _parse(raw.get("start_time")), _parse(raw.get("end_time"))
            if raw.get("status") == 2 and raw.get("user_id") and start and end:
                out.append((int(raw["user_id"]), start, end))
        return out

    async def list_shifts(self, user_id: int, location_id: int, start: date, end: date) -> list[WiwShift]:
        """The user's shifts on one schedule (location), starting from `start` through the end of `end` (New York)."""
        lo = datetime.combine(start, time(), tzinfo=TZ)
        hi = datetime.combine(end + timedelta(days=1), time(), tzinfo=TZ)
        params = {"start": lo.isoformat(), "end": hi.isoformat(), "user_id": str(user_id),
                  "location_id": str(location_id), "unpublished": "true"}
        data = await self._request("GET", "/2/shifts", params=params)
        shifts = []
        for raw in data.get("shifts") or []:
            shift = _shift(raw)
            # Guard: never hand back another user's shift, another schedule's shift or one outside the window,
            # whatever the API returned. Only these shifts are ever replaced.
            if shift.user_id != user_id or shift.location_id != location_id:
                continue
            try:
                begins = parsedate_to_datetime(shift.start)
            except (TypeError, ValueError):
                continue
            if lo <= begins < hi:
                shifts.append(shift)
        return shifts

    async def create_shift(self, *, user_id: int, location_id: int, color: str, start: str, end: str) -> WiwShift:
        body = {
            "user_id": user_id,
            "location_id": location_id,
            "color": color,
            "start_time": start,
            "end_time": end,
            "published": True,
        }
        data = await self._request("POST", "/2/shifts", json=body)
        return _shift(data["shift"])

    async def delete_shift(self, shift_id: int) -> None:
        await self._request("DELETE", f"/2/shifts/{shift_id}")
