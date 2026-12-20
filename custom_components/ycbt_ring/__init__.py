"""YCBT Ring — local Bluetooth sync via any HA adapter/proxy."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv

from .const import (
    CONF_ADDRESS,
    CONF_BEDTIME_END,
    CONF_BEDTIME_START,
    CONF_NIGHT_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL,
    DEFAULT_BEDTIME_END,
    DEFAULT_BEDTIME_START,
    DEFAULT_NIGHT_SCAN_INTERVAL_MIN,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
    SERVICE_SYNC_NOW,
)
from .coordinator import YcbtRingCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BUTTON, Platform.UPDATE]

type YcbtConfigEntry = ConfigEntry[YcbtRingCoordinator]

SYNC_NOW_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: YcbtConfigEntry) -> bool:
    """Set up one ring from a config entry."""
    address = entry.data[CONF_ADDRESS]
    opts = entry.options
    day = opts.get(
        CONF_SCAN_INTERVAL,
        entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MIN),
    )
    night = opts.get(CONF_NIGHT_SCAN_INTERVAL, DEFAULT_NIGHT_SCAN_INTERVAL_MIN)
    bedtime_start = opts.get(CONF_BEDTIME_START, DEFAULT_BEDTIME_START)
    bedtime_end = opts.get(CONF_BEDTIME_END, DEFAULT_BEDTIME_END)
    _LOGGER.info(
        "effective options address=%s day=%sm night=%sm bedtime=%s-%s "
        "options_persisted=%s",
        address,
        day,
        night,
        bedtime_start,
        bedtime_end,
        bool(opts),
    )
    coordinator = YcbtRingCoordinator(
        hass,
        address=address,
        name=entry.title,
        day_minutes=int(day),
        night_minutes=int(night),
        bedtime_start=str(bedtime_start),
        bedtime_end=str(bedtime_end),
    )
    await coordinator.async_load_journal()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # First refresh runs before entities create the device; sync registry now.
    coordinator.async_sync_sw_version()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    if not hass.services.has_service(DOMAIN, SERVICE_SYNC_NOW):

        async def _async_sync_now(call: ServiceCall) -> None:
            entry_id = call.data.get("entry_id")
            targets: list[YcbtConfigEntry] = []
            if entry_id:
                target = hass.config_entries.async_get_entry(entry_id)
                if target and target.domain == DOMAIN and target.runtime_data:
                    targets.append(target)  # type: ignore[arg-type]
            else:
                targets = [
                    e  # type: ignore[misc]
                    for e in hass.config_entries.async_entries(DOMAIN)
                    if getattr(e, "runtime_data", None) is not None
                ]
            if not targets:
                _LOGGER.warning("sync_now: no loaded YCBT Ring entries matched")
                return
            for target in targets:
                await target.runtime_data.async_request_refresh()

        hass.services.async_register(
            DOMAIN, SERVICE_SYNC_NOW, _async_sync_now, schema=SYNC_NOW_SCHEMA
        )

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: YcbtConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and not hass.config_entries.async_entries(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_SYNC_NOW)
    return unload_ok
