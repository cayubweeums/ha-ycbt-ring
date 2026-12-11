"""Constants for the YCBT Ring integration."""

from __future__ import annotations

DOMAIN = "ycbt_ring"
DEFAULT_NAME = "YCBT Ring"
DEFAULT_SCAN_INTERVAL_MIN = 30

CONF_ADDRESS = "address"
CONF_SCAN_INTERVAL = "scan_interval"

# Proven Phase-1 metrics (sleep deferred until SLEEP history OK).
SENSOR_KEYS = (
    "battery",
    "steps",
    "heart_rate",
    "spo2",
    "blood_pressure_systolic",
    "blood_pressure_diastolic",
    "hrv",
    "last_sync",
)
