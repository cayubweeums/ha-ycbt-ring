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
# After RF miss/connect/sync fail: retry sooner for a few polls, then resume day/night.
RF_BACKOFF_MINUTES = 2
RF_BACKOFF_MAX_STREAK = 5
# After bedtime_end / long RF gap: denser polls to catch finalized sleep.
POST_WAKE_BURST_MINUTES = 2
POST_WAKE_WINDOW_MINUTES = 90
POST_WAKE_BURST_POLLS = 6
LONG_RF_GAP_MINUTES = 45
SERVICE_SYNC_NOW = "sync_now"
# Skip connect storms when best recent RSSI is below this (dBm).
MIN_CONNECT_RSSI = -90
NO_RSSI_VALUE = -127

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
    "ble_source",
    "ble_rssi",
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


def next_poll_minutes_after_outcome(
    *,
    success: bool,
    fail_streak: int,
    schedule_minutes: int,
    backoff_minutes: int = RF_BACKOFF_MINUTES,
    max_streak: int = RF_BACKOFF_MAX_STREAK,
) -> tuple[int, int]:
    """Return (poll_minutes, new_fail_streak) after a sync outcome.

    Failures use a short backoff for up to max_streak polls, then resume the
    day/night schedule until a success clears the streak.
    """
    if success:
        return max(1, int(schedule_minutes)), 0
    streak = int(fail_streak) + 1
    if streak <= max_streak:
        return max(1, int(backoff_minutes)), streak
    return max(1, int(schedule_minutes)), streak


def minutes_since_hhmm(now: datetime, hhmm: str) -> int:
    """Whole minutes since the most recent occurrence of HH:MM (0 if exact)."""
    target = parse_hhmm(hhmm)
    local = now.replace(tzinfo=None) if now.tzinfo is None else now.astimezone().replace(tzinfo=None)
    candidate = local.replace(hour=target.hour, minute=target.minute, second=0, microsecond=0)
    if candidate > local:
        candidate -= timedelta(days=1)
    return max(0, int((local - candidate).total_seconds() // 60))


def in_post_wake_window(
    now: datetime,
    bedtime_end: str,
    *,
    window_minutes: int = POST_WAKE_WINDOW_MINUTES,
) -> bool:
    """True for window_minutes after bedtime_end (local clock)."""
    return minutes_since_hhmm(now, bedtime_end) < int(window_minutes)


def is_gatt_characteristic_missing(err: BaseException) -> bool:
    """True when Bleak reports a missing GATT characteristic (stale service cache)."""
    text = f"{type(err).__name__}: {err}".lower()
    return "characteristic" in text and "not found" in text


def rank_scanner_rows(
    rows: list[tuple[str, int | None]],
    *,
    no_rssi: int = NO_RSSI_VALUE,
) -> list[tuple[str, int]]:
    """Sort (source, rssi) strongest-first; missing RSSI sorts as no_rssi."""
    scored = [(src, int(rssi) if rssi is not None else no_rssi) for src, rssi in rows]
    return sorted(scored, key=lambda item: item[1], reverse=True)


def is_rssi_too_weak(
    rssi: int | None,
    *,
    min_rssi: int = MIN_CONNECT_RSSI,
) -> bool:
    """True when a known RSSI is below the connect gate (unknown RSSI is not gated)."""
    return rssi is not None and int(rssi) < int(min_rssi)


def format_scanner_rank_log(ranked: list[tuple[str, int]]) -> str:
    """Compact 'source:rssi, …' for one INFO line."""
    if not ranked:
        return "(none)"
    return ", ".join(f"{src}:{rssi}" for src, rssi in ranked)
