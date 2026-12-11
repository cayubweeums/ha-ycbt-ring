"""Constants for the YCBT Ring integration."""

from __future__ import annotations

DOMAIN = "ycbt_ring"
DEFAULT_NAME = "YCBT Ring"
DEFAULT_SCAN_INTERVAL_MIN = 30

CONF_ADDRESS = "address"
CONF_SCAN_INTERVAL = "scan_interval"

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
    "last_sync",
)
