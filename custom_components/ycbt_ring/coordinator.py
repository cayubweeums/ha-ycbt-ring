"""DataUpdateCoordinator — connect via HA Bluetooth (any adapter/proxy)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_BEDTIME_END,
    DEFAULT_BEDTIME_START,
    DEFAULT_NIGHT_SCAN_INTERVAL_MIN,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
    RF_BACKOFF_MAX_STREAK,
    RF_BACKOFF_MINUTES,
    merge_sync_state,
    next_poll_minutes_after_outcome,
    resolve_scan_interval_minutes,
)
from .sync import collect_metrics

_LOGGER = logging.getLogger(__name__)


class YcbtRingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll the ring through whichever HA Bluetooth scanner hears it best."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        address: str,
        name: str,
        day_minutes: int = DEFAULT_SCAN_INTERVAL_MIN,
        night_minutes: int = DEFAULT_NIGHT_SCAN_INTERVAL_MIN,
        bedtime_start: str = DEFAULT_BEDTIME_START,
        bedtime_end: str = DEFAULT_BEDTIME_END,
    ) -> None:
        self.address = address.upper()
        self.device_name = name
        self.day_minutes = int(day_minutes)
        self.night_minutes = int(night_minutes)
        self.bedtime_start = bedtime_start
        self.bedtime_end = bedtime_end
        # First refresh stays under setup timeout: history+battery (+ history vitals); live next poll.
        self._quick_first = True
        self._rf_fail_streak = 0
        minutes, night = resolve_scan_interval_minutes(
            dt_util.now(),
            day_minutes=self.day_minutes,
            night_minutes=self.night_minutes,
            bedtime_start=self.bedtime_start,
            bedtime_end=self.bedtime_end,
        )
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{address}",
            update_interval=timedelta(minutes=minutes),
        )
        _LOGGER.info(
            "poll schedule day=%sm night=%sm window=%s-%s initial=%sm night_active=%s "
            "rf_backoff=%sm x%s",
            self.day_minutes,
            self.night_minutes,
            self.bedtime_start,
            self.bedtime_end,
            minutes,
            night,
            RF_BACKOFF_MINUTES,
            RF_BACKOFF_MAX_STREAK,
        )

    def _apply_schedule(self, *, failed: bool, now: datetime | None = None) -> None:
        """Set update_interval from day/night, with temporary short RF backoff on fail."""
        schedule_minutes, night = resolve_scan_interval_minutes(
            now or dt_util.now(),
            day_minutes=self.day_minutes,
            night_minutes=self.night_minutes,
            bedtime_start=self.bedtime_start,
            bedtime_end=self.bedtime_end,
        )
        minutes, self._rf_fail_streak = next_poll_minutes_after_outcome(
            success=not failed,
            fail_streak=self._rf_fail_streak,
            schedule_minutes=schedule_minutes,
        )
        new_interval = timedelta(minutes=minutes)
        if self.update_interval != new_interval:
            if failed and self._rf_fail_streak <= RF_BACKOFF_MAX_STREAK:
                _LOGGER.info(
                    "poll interval -> %sm (rf_backoff streak=%s/%s)",
                    minutes,
                    self._rf_fail_streak,
                    RF_BACKOFF_MAX_STREAK,
                )
            else:
                _LOGGER.info(
                    "poll interval -> %sm (night_active=%s window=%s-%s rf_streak=%s)",
                    minutes,
                    night,
                    self.bedtime_start,
                    self.bedtime_end,
                    self._rf_fail_streak,
                )
            self.update_interval = new_interval

    def _failure_snapshot(self, err: BaseException) -> dict[str, Any]:
        """Mark failure; keep last-good metrics when present (soft-fail even on first poll)."""
        failed = dict(self.data or {})
        failed["debug_sync_ok"] = False
        failed["debug_last_error"] = str(err)[:240]
        failed["last_sync_attempt"] = datetime.now(timezone.utc)
        # Do not touch last_sync / last_sync_success — those stay at last success only.
        if self.data:
            _LOGGER.warning(
                "keeping last-good for %s after fail: %s",
                self.address,
                failed["debug_last_error"],
            )
        else:
            _LOGGER.warning(
                "soft-fail first/empty sync for %s: %s",
                self.address,
                failed["debug_last_error"],
            )
        return failed

    async def _async_update_data(self) -> dict[str, Any]:
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            self._apply_schedule(failed=True)
            err = UpdateFailed(
                f"Ring {self.address} not seen by any Bluetooth adapter/proxy. "
                "Walk nearer a proxy or wait for an advertisement."
            )
            return self._failure_snapshot(err)

        _LOGGER.info(
            "connect attempt address=%s name=%s rssi=%s source=%s",
            self.address,
            getattr(ble_device, "name", None),
            getattr(ble_device, "rssi", None),
            getattr(ble_device, "source", None),
        )
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self.device_name or self.address,
                max_attempts=4,
                ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                    self.hass, self.address, connectable=True
                ),
            )
        except Exception as err:
            self._apply_schedule(failed=True)
            return self._failure_snapshot(err)

        quick = self._quick_first
        self._quick_first = False
        try:
            fresh = await collect_metrics(client, quick=quick)
        except Exception as err:
            _LOGGER.exception("Sync failed for %s", self.address)
            self._apply_schedule(failed=True)
            return self._failure_snapshot(err)

        self._apply_schedule(failed=False)
        data = merge_sync_state(self.data, fresh)
        data["debug_sync_ok"] = True
        data["debug_last_error"] = None
        # last_sync from collect_metrics is the success timestamp; mirror it.
        success_at = data.get("last_sync") or datetime.now(timezone.utc)
        data["last_sync"] = success_at
        data["last_sync_success"] = success_at
        data["last_sync_attempt"] = success_at
        return data
