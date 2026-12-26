"""Timezone-aware quiet hours helpers for the Nest Hub keep-alive daemon."""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

# Fallback offsets for common fixed-offset timezones if Alpine's `tzdata` package
# is not installed inside iSH.
_FALLBACK_OFFSETS: dict[str, tuple[int, str]] = {
    "Asia/Singapore": (8, "SGT"),
    "Asia/Kuala_Lumpur": (8, "MYT"),
    "Asia/Hong_Kong": (8, "HKT"),
    "Asia/Taipei": (8, "CST"),
    "Asia/Tokyo": (9, "JST"),
    "UTC": (0, "UTC"),
}


def parse_hhmm(value: str) -> time:
    """Parse a 24-hour 'HH:MM' string into a datetime.time object."""
    cleaned = value.strip()
    parts = cleaned.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid time '{value}'. Expected 24-hour HH:MM format (e.g. '23:30').")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range '{value}'. Hour must be 00-23 and minute 00-59.")
    return time(hour=hour, minute=minute)


def resolve_timezone(tz_name: str) -> tzinfo:
    """Resolve an IANA timezone name with a safe fallback when tzdata is absent."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name in _FALLBACK_OFFSETS:
            hours, abbr = _FALLBACK_OFFSETS[tz_name]
            logger.warning(
                "System tzdata not found for '%s'; falling back to fixed UTC%+03d:00 (%s). "
                "Install 'apk add tzdata' for full IANA timezone support.",
                tz_name,
                hours,
                abbr,
            )
            return timezone(timedelta(hours=hours), name=abbr)
        raise ValueError(
            f"Timezone '{tz_name}' not found. On Alpine Linux / iSH, run: apk add tzdata"
        ) from None


def is_quiet_hours(
    now: datetime | time,
    start: time | None,
    end: time | None,
) -> bool:
    """Return True if `now` falls inside the [start, end) quiet window.

    Handles both overnight windows (e.g. 23:30 -> 07:00) and same-day windows
    (e.g. 01:00 -> 06:00). Returns False when quiet hours are disabled or equal.
    """
    if start is None or end is None or start == end:
        return False

    current = now.timetz().replace(tzinfo=None) if isinstance(now, datetime) else now

    if start < end:
        return start <= current < end
    # Wraps across midnight (e.g., 23:30 to 07:00)
    return current >= start or current < end
