"""One clock for the whole app: wall time in the configured time zone (`Config.tz`).

Timestamps are stored as naive local wall time of that zone (as all existing data is);
`create_app` sets the zone once, so model defaults use it too. An unknown or invalid zone
name falls back to the system's local time instead of failing.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_default_tz = "Europe/Berlin"


def set_default_tz(tz: str) -> None:
    global _default_tz
    _default_tz = tz


def local_now(tz: str | None = None) -> datetime:
    """Now as naive wall time in `tz` (default: the configured zone)."""
    try:
        zone = ZoneInfo(tz or _default_tz)
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.now()
    return datetime.now(zone).replace(tzinfo=None)


def local_today(tz: str | None = None) -> date:
    return local_now(tz).date()
