"""Constants for the YCBT Ring integration."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

DOMAIN = "ycbt_ring"
DEFAULT_NAME = "YCBT Ring"
DEFAULT_SCAN_INTERVAL_MIN = 30
DEFAULT_NIGHT_SCAN_INTERVAL_MIN = 10
DEFAULT_BEDTIME_START = "22:00"
DEFAULT_BEDTIME_END = "07:00"

CONF_ADDRESS = "address"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_NIGHT_SCAN_INTERVAL = "night_scan_interval"
CONF_BEDTIME_START = "bedtime_start"
CONF_BEDTIME_END = "bedtime_end"

# Completed sleep from 0x0504; debug_* captures in-progress experiment fields.
SENSOR_KEYS = (
    "battery",
    "steps",
    "heart_rate",
    "spo2",
    "blood_pressure_systolic",
    "blood_pressure_diastolic",
    "hrv",
    "sleep_duration_hours",
    "sleep_start",
    "sleep_end",
    "debug_sleep_in_progress",
    "debug_sleep_start",
    "debug_sleep_duration_hours",
    "debug_sleep_segment_count",
    "debug_sleep_in_progress_count",
    "debug_sleep_session_total",
    "debug_sleep_history_bytes",
    "debug_sync_ok",
    "debug_last_error",
    "last_sync",
    "last_sync_attempt",
    "last_sync_success",
)


def merge_sync_state(previous: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Overlay keys present in new onto previous.

    Absent keys keep last-good values so partial/quick syncs do not blank metrics.
    Explicit None in new clears a key (e.g. debug_last_error after success).
    """
    merged = dict(previous or {})
    merged.update(new)
    return merged


def parse_hhmm(value: str) -> time:
    """Parse HH:MM (24h) into a time."""
    hour_s, minute_s = value.strip().split(":", 1)
    hour, minute = int(hour_s), int(minute_s)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid HH:MM: {value!r}")
    return time(hour, minute)


def in_bedtime_window(now: datetime, start: time, end: time) -> bool:
    """True when local clock is inside [start, end), supporting midnight wrap."""
    t = now.timetz().replace(tzinfo=None) if now.tzinfo else now.time()
    if start == end:
        return True  # whole day treated as night window
    if start < end:
        return start <= t < end
    return t >= start or t < end


def _minutes_until(now: datetime, target: time) -> int:
    """Whole minutes from now until the next occurrence of target (min 1)."""
    local = now.replace(tzinfo=None) if now.tzinfo is None else now.astimezone().replace(tzinfo=None)
    candidate = local.replace(hour=target.hour, minute=target.minute, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    mins = int((candidate - local).total_seconds() // 60)
    return max(1, mins)


def resolve_scan_interval_minutes(
    now: datetime,
    *,
    day_minutes: int,
    night_minutes: int,
    bedtime_start: str,
    bedtime_end: str,
) -> tuple[int, bool]:
    """Return (minutes until next poll, in_night_window).

    Uses the night interval inside the bedtime window and the day interval outside,
    but shortens the wait so a window boundary wakes the coordinator promptly.
    """
    start = parse_hhmm(bedtime_start)
    end = parse_hhmm(bedtime_end)
    night = in_bedtime_window(now, start, end)
    base = int(night_minutes if night else day_minutes)
    boundary = end if night else start
    wait = min(base, _minutes_until(now, boundary))
    return max(1, wait), night
