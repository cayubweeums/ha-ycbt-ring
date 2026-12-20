"""DataUpdateCoordinator — connect via HA Bluetooth (any adapter/proxy)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_BEDTIME_END,
    DEFAULT_BEDTIME_START,
    DEFAULT_NIGHT_SCAN_INTERVAL_MIN,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
    LONG_RF_GAP_MINUTES,
    MIN_CONNECT_RSSI,
    POST_WAKE_BURST_MINUTES,
    POST_WAKE_BURST_POLLS,
    PRE_WAKE_BURST_MINUTES,
    RF_BACKOFF_MAX_STREAK,
    RF_BACKOFF_MINUTES,
    compute_awaiting_finalize,
    format_scanner_rank_log,
    in_pre_wake_window,
    in_post_wake_window,
    is_gatt_characteristic_missing,
    is_rssi_too_weak,
    merge_sync_state,
    next_poll_minutes_after_outcome,
    rank_scanner_rows,
    resolve_scan_interval_minutes,
    sleep_fingerprint,
)
from .scoring import score_nights
from .sync import collect_metrics

_LOGGER = logging.getLogger(__name__)
_SCORE_INTERNAL_KEYS = (
    "_sleep_sessions",
    "_heart_samples",
    "_body_samples",
    "_all_samples",
)
_NIGHT_STORE_VERSION = 1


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
        self._burst_remaining = 0
        self._ota_active = False
        self._ble_lock = asyncio.Lock()
        self._nights: list[dict[str, Any]] = []
        self._journal_loaded = False
        self._night_store: Store[dict[str, Any]] = Store(
            hass, _NIGHT_STORE_VERSION, f"{DOMAIN}_{self.address}_nights"
        )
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
            "rf_backoff=%sm x%s post_wake=%sm/%sm min_connect_rssi=%s",
            self.day_minutes,
            self.night_minutes,
            self.bedtime_start,
            self.bedtime_end,
            minutes,
            night,
            RF_BACKOFF_MINUTES,
            RF_BACKOFF_MAX_STREAK,
            POST_WAKE_BURST_MINUTES,
            POST_WAKE_BURST_POLLS,
            MIN_CONNECT_RSSI,
        )

    def _apply_schedule(self, *, failed: bool, now: datetime | None = None) -> None:
        """Set update_interval from day/night, RF backoff, and post-wake burst."""
        now = now or dt_util.now()
        schedule_minutes, night = resolve_scan_interval_minutes(
            now,
            day_minutes=self.day_minutes,
            night_minutes=self.night_minutes,
            bedtime_start=self.bedtime_start,
            bedtime_end=self.bedtime_end,
        )
        prev_streak = self._rf_fail_streak
        minutes, self._rf_fail_streak = next_poll_minutes_after_outcome(
            success=not failed,
            fail_streak=self._rf_fail_streak,
            schedule_minutes=schedule_minutes,
        )
        reason = "schedule"
        if failed and self._rf_fail_streak <= RF_BACKOFF_MAX_STREAK:
            reason = f"rf_backoff streak={self._rf_fail_streak}/{RF_BACKOFF_MAX_STREAK}"
        elif not failed:
            if prev_streak > 0:
                self._burst_remaining = max(self._burst_remaining, POST_WAKE_BURST_POLLS)
            last_ok = (self.data or {}).get("last_sync_success")
            if isinstance(last_ok, datetime):
                gap_m = (
                    datetime.now(timezone.utc) - last_ok.astimezone(timezone.utc)
                ).total_seconds() / 60
                if gap_m >= LONG_RF_GAP_MINUTES:
                    self._burst_remaining = max(
                        self._burst_remaining, POST_WAKE_BURST_POLLS
                    )
            if in_post_wake_window(now, self.bedtime_end):
                minutes = min(minutes, POST_WAKE_BURST_MINUTES)
                reason = "post_wake_window"
            elif in_pre_wake_window(now, self.bedtime_end) and night:
                minutes = min(minutes, PRE_WAKE_BURST_MINUTES)
                reason = "pre_wake_window"
            elif self._burst_remaining > 0:
                minutes = min(minutes, POST_WAKE_BURST_MINUTES)
                self._burst_remaining -= 1
                reason = f"post_wake_burst left={self._burst_remaining}"

        new_interval = timedelta(minutes=minutes)
        if self.update_interval != new_interval:
            _LOGGER.info(
                "poll interval -> %sm (%s night_active=%s rf_streak=%s)",
                minutes,
                reason,
                night,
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

    def _log_sync_outcome(
        self,
        *,
        ok: bool,
        rssi: int | None,
        source: str | None,
        err: str | None,
        quick: bool,
        attempt: Any = None,
        success: Any = None,
    ) -> None:
        _LOGGER.info(
            "sync_outcome address=%s ok=%s rssi=%s source=%s attempt=%s success=%s "
            "err=%s quick=%s rf_streak=%s",
            self.address,
            ok,
            rssi,
            source,
            attempt,
            success,
            (err or "")[:120] or None,
            quick,
            self._rf_fail_streak,
        )

    def _ranked_scanners(self) -> list[tuple[str, int]]:
        """Return (source, rssi) for every scanner that recently heard the MAC."""
        devices = bluetooth.async_scanner_devices_by_address(
            self.hass, self.address, connectable=True
        )
        rows: list[tuple[str, int | None]] = []
        for device in devices:
            adv = getattr(device, "advertisement", None)
            ble = getattr(device, "ble_device", None)
            scanner = getattr(device, "scanner", None)
            rssi = getattr(adv, "rssi", None)
            if rssi is None:
                rssi = getattr(ble, "rssi", None)
            source = (
                getattr(scanner, "source", None)
                or getattr(ble, "source", None)
                or "?"
            )
            rows.append((str(source), rssi if rssi is None else int(rssi)))
        return rank_scanner_rows(rows)

    async def _connect(self):
        ranked = self._ranked_scanners()
        _LOGGER.info(
            "scanner candidates address=%s ranked=%s winner_will_follow_ha",
            self.address,
            format_scanner_rank_log(ranked),
        )
        best_rssi = ranked[0][1] if ranked else None
        best_source = ranked[0][0] if ranked else None
        if is_rssi_too_weak(best_rssi):
            err = UpdateFailed(
                f"Ring {self.address} best RSSI {best_rssi} dBm below gate "
                f"{MIN_CONNECT_RSSI}; skipping connect"
            )
            err.ycbt_ble_rssi = best_rssi  # type: ignore[attr-defined]
            err.ycbt_ble_source = best_source  # type: ignore[attr-defined]
            raise err

        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            raise UpdateFailed(
                f"Ring {self.address} not seen by any Bluetooth adapter/proxy. "
                "Walk nearer a proxy or wait for an advertisement."
            )
        rssi = getattr(ble_device, "rssi", None)
        source = getattr(ble_device, "source", None)
        if is_rssi_too_weak(rssi if rssi is None else int(rssi)):
            raise UpdateFailed(
                f"Ring {self.address} chosen RSSI {rssi} dBm below gate "
                f"{MIN_CONNECT_RSSI}; skipping connect"
            )
        _LOGGER.info(
            "connect attempt address=%s name=%s rssi=%s source=%s",
            self.address,
            getattr(ble_device, "name", None),
            rssi,
            source,
        )
        client = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            self.device_name or self.address,
            max_attempts=4,
            ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            ),
        )
        return client, rssi if rssi is None else int(rssi), str(source) if source else None

    async def _collect_with_gatt_retry(self, client: Any, *, quick: bool) -> dict[str, Any]:
        """collect_metrics once; on missing characteristic clear cache and retry once."""
        prior_fp = sleep_fingerprint(self.data)
        try:
            return await collect_metrics(
                client, quick=quick, prior_sleep_fingerprint=prior_fp
            )
        except Exception as err:
            if not is_gatt_characteristic_missing(err):
                raise
            clear = getattr(client, "clear_cache", None)
            if clear is None:
                raise
            _LOGGER.warning(
                "characteristic missing for %s; clearing GATT cache and retrying once: %s",
                self.address,
                err,
            )
            try:
                await clear()
            except Exception:
                _LOGGER.exception("clear_cache failed for %s", self.address)
            try:
                await client.disconnect()
            except Exception:
                pass
            client, _, _ = await self._connect()
            return await collect_metrics(
                client,
                quick=quick,
                prior_sleep_fingerprint=sleep_fingerprint(self.data),
            )

    def _attach_radio(self, data: dict[str, Any], err: BaseException | None = None,
                      ble_rssi: int | None = None, ble_source: str | None = None) -> None:
        if ble_rssi is None and err is not None:
            ble_rssi = getattr(err, "ycbt_ble_rssi", None)
        if ble_source is None and err is not None:
            ble_source = getattr(err, "ycbt_ble_source", None)
        if ble_rssi is not None:
            data["ble_rssi"] = ble_rssi
        if ble_source is not None:
            data["ble_source"] = ble_source

    def _set_awaiting_finalize(self, data: dict[str, Any], now: datetime | None = None) -> None:
        now = now or dt_util.now()
        sleep_end = data.get("sleep_end")
        if not isinstance(sleep_end, datetime):
            sleep_end = None
        data["debug_awaiting_finalize"] = compute_awaiting_finalize(
            now,
            bedtime_start=self.bedtime_start,
            bedtime_end=self.bedtime_end,
            sleep_end=sleep_end,
        )

    def async_sync_sw_version(self, firmware: str | None = None) -> None:
        """Write device-registry sw_version from live 0x0200 (DeviceInfo alone lags)."""
        fw = firmware if firmware is not None else (self.data or {}).get("firmware")
        if not fw:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(
            identifiers={(DOMAIN, format_mac(self.address))}
        )
        if device is None or device.sw_version == str(fw):
            return
        registry.async_update_device(device.id, sw_version=str(fw))
        _LOGGER.info(
            "device_registry sw_version %s -> %s address=%s",
            device.sw_version,
            fw,
            self.address,
        )

    @property
    def ota_active(self) -> bool:
        """True while an AE00 OTA flash owns the ring BLE link."""
        return self._ota_active

    OTA_POST_POLL_SETTLE_S = 2.0

    @asynccontextmanager
    async def async_ota_session(
        self, *, settle_after_poll: float = OTA_POST_POLL_SETTLE_S
    ) -> AsyncIterator[None]:
        """Pause scheduled BLE polls and wait for any in-flight sync to finish."""
        self._ota_active = True
        try:
            was_locked = self._ble_lock.locked()
            async with self._ble_lock:
                if was_locked and settle_after_poll > 0:
                    await asyncio.sleep(settle_after_poll)
                yield
        finally:
            self._ota_active = False

    async def _async_update_data(self) -> dict[str, Any]:
        if self._ota_active:
            _LOGGER.info(
                "skipping BLE poll for %s: OTA flash in progress", self.address
            )
            return dict(self.data or {})
        async with self._ble_lock:
            if self._ota_active:
                _LOGGER.info(
                    "skipping BLE poll for %s: OTA flash in progress", self.address
                )
                return dict(self.data or {})
            return await self._async_poll_locked()

    async def async_load_journal(self) -> None:
        """Restore persisted night summaries used for averages and recovery baselines."""
        if self._journal_loaded:
            return
        stored = await self._night_store.async_load()
        nights = (stored or {}).get("nights") or []
        self._nights = [row for row in nights if isinstance(row, dict)]
        self._journal_loaded = True

    def _strip_score_internals(self, data: dict[str, Any]) -> dict[str, Any]:
        for key in _SCORE_INTERNAL_KEYS:
            data.pop(key, None)
        return data

    async def _apply_scores(self, data: dict[str, Any]) -> dict[str, Any]:
        await self.async_load_journal()
        sessions = data.get("_sleep_sessions") or []
        scored = score_nights(
            sessions,
            journal=self._nights,
            heart_samples=data.get("_heart_samples"),
            body_samples=data.get("_body_samples"),
            all_samples=data.get("_all_samples"),
        )
        self._strip_score_internals(data)
        if scored.get("nights"):
            self._nights = scored["nights"]
            await self._night_store.async_save({"nights": self._nights})
        for key in (
            "sleep_score",
            "recovery_score",
            "sleep_avg_7d",
            "sleep_avg_14d",
            "overnight_rhr",
            "overnight_hrv",
            "score_extra",
            "recovery_extra",
        ):
            if key in scored:
                data[key] = scored[key]
        if scored.get("sleep_score") is not None:
            _LOGGER.info(
                "scores sleep=%s recovery=%s avg7=%s rhr=%s hrv=%s nights=%s",
                scored.get("sleep_score"),
                scored.get("recovery_score"),
                scored.get("sleep_avg_7d"),
                scored.get("overnight_rhr"),
                scored.get("overnight_hrv"),
                (scored.get("score_extra") or {}).get("nights_used"),
            )
        return data

    async def _async_poll_locked(self) -> dict[str, Any]:
        await self.async_load_journal()
        quick = self._quick_first
        ble_rssi: int | None = None
        ble_source: str | None = None
        prior_fp = sleep_fingerprint(self.data)
        try:
            client, ble_rssi, ble_source = await self._connect()
        except Exception as err:
            self._apply_schedule(failed=True)
            failed = self._failure_snapshot(err)
            self._attach_radio(failed, err=err)
            self._set_awaiting_finalize(failed)
            self._log_sync_outcome(
                ok=False,
                rssi=failed.get("ble_rssi"),
                source=failed.get("ble_source"),
                err=str(err),
                quick=quick,
                attempt=failed.get("last_sync_attempt"),
                success=failed.get("last_sync_success"),
            )
            return failed

        self._quick_first = False
        try:
            fresh = await self._collect_with_gatt_retry(client, quick=quick)
        except Exception as err:
            _LOGGER.exception("Sync failed for %s", self.address)
            self._apply_schedule(failed=True)
            failed = self._failure_snapshot(err)
            self._attach_radio(failed, ble_rssi=ble_rssi, ble_source=ble_source)
            self._set_awaiting_finalize(failed)
            self._log_sync_outcome(
                ok=False,
                rssi=failed.get("ble_rssi"),
                source=failed.get("ble_source"),
                err=str(err),
                quick=quick,
                attempt=failed.get("last_sync_attempt"),
                success=failed.get("last_sync_success"),
            )
            return failed

        self._apply_schedule(failed=False)
        data = merge_sync_state(self.data, fresh)
        try:
            data = await self._apply_scores(data)
        except Exception:  # noqa: BLE001 — keep last-good metrics if scoring fails
            _LOGGER.exception("score failed address=%s", self.address)
            self._strip_score_internals(data)
        data["debug_sync_ok"] = True
        data["debug_last_error"] = None
        self._attach_radio(data, ble_rssi=ble_rssi, ble_source=ble_source)
        # last_sync from collect_metrics is the success timestamp; mirror it.
        success_at = data.get("last_sync") or datetime.now(timezone.utc)
        data["last_sync"] = success_at
        data["last_sync_success"] = success_at
        data["last_sync_attempt"] = success_at
        self._set_awaiting_finalize(data)
        new_fp = sleep_fingerprint(data)
        if prior_fp != new_fp and data.get("sleep_end") is not None:
            _LOGGER.info(
                "new_completed_sleep address=%s duration=%s start=%s end=%s "
                "history_bytes=%s sessions=%s",
                self.address,
                data.get("sleep_duration_hours"),
                data.get("sleep_start"),
                data.get("sleep_end"),
                data.get("debug_sleep_history_bytes"),
                data.get("debug_sleep_session_total"),
            )
        elif prior_fp != new_fp:
            _LOGGER.info(
                "sleep_history_changed address=%s history_bytes=%s sessions=%s",
                self.address,
                data.get("debug_sleep_history_bytes"),
                data.get("debug_sleep_session_total"),
            )
        self._log_sync_outcome(
            ok=True,
            rssi=data.get("ble_rssi"),
            source=data.get("ble_source"),
            err=None,
            quick=quick,
            attempt=success_at,
            success=success_at,
        )
        self.async_sync_sw_version(data.get("firmware"))
        return data
