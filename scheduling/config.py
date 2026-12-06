"""Settings for the weekly schedule form: env vars plus config/scheduling.json (gitignored)."""
import json
import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "scheduling.json"
ENV_NAMES = ("SCHEDULE_CHANNEL_ID", "SCHEDULE_OWNER_USER_ID", "WIW_API_KEY", "WIW_EMAIL", "WIW_PASSWORD")


@dataclass(frozen=True)
class Location:
    name: str
    wiw_location_id: int
    color: str


@dataclass(frozen=True)
class SchedulingConfig:
    channel_id: int
    owner_user_id: int
    wiw_api_key: str
    wiw_email: str
    wiw_password: str
    locations: tuple[Location, ...]

    def location(self, name: str) -> Location:
        return next(loc for loc in self.locations if loc.name == name)


def scheduling_enabled() -> bool:
    return all(os.getenv(n, "").strip() for n in ENV_NAMES) and CONFIG_PATH.exists()


def load_config(path: Path = CONFIG_PATH) -> SchedulingConfig:
    raw = json.loads(path.read_text())
    locations = tuple(
        Location(str(x["name"]).strip(), int(x["wiw_location_id"]), str(x["color"]).strip()) for x in raw["locations"]
    )
    names = [loc.name for loc in locations]
    # The example file ships 0 as a placeholder; When I Work refuses such a shift ("A Location ID is required").
    unset = [loc.name for loc in locations if loc.wiw_location_id <= 0]
    if unset:
        raise ValueError(f"config/scheduling.json has no wiw_location_id for: {', '.join(unset)}")
    if not locations or len(set(names)) != len(names):
        raise ValueError("config/scheduling.json needs a non-empty list of locations with unique names")
    if len(locations) > 25:
        raise ValueError("Discord selects hold at most 25 options")
    env = {n: os.environ[n].strip() for n in ENV_NAMES}
    return SchedulingConfig(
        channel_id=int(env["SCHEDULE_CHANNEL_ID"]),
        owner_user_id=int(env["SCHEDULE_OWNER_USER_ID"]),
        wiw_api_key=env["WIW_API_KEY"],
        wiw_email=env["WIW_EMAIL"],
        wiw_password=env["WIW_PASSWORD"],
        locations=locations,
    )
