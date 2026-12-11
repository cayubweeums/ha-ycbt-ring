"""DataUpdateCoordinator — connect via HA Bluetooth (any adapter/proxy)."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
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
        update_interval: timedelta,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{address}",
            update_interval=update_interval,
        )
        self.address = address.upper()
        self.device_name = name
        # First refresh stays under setup timeout: history+battery (+ history vitals); live next poll.
        self._quick_first = True

    async def _async_update_data(self) -> dict[str, Any]:
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            raise UpdateFailed(
                f"Ring {self.address} not seen by any Bluetooth adapter/proxy. "
                "Walk nearer a proxy or wait for an advertisement."
            )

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
            raise UpdateFailed(f"Connect failed: {err}") from err

        quick = self._quick_first
        self._quick_first = False
        try:
            return await collect_metrics(client, quick=quick)
        except Exception as err:
            _LOGGER.exception("Sync failed for %s", self.address)
            raise UpdateFailed(f"Sync failed: {err}") from err
