"""YCBT Ring — local Bluetooth sync via any HA adapter/proxy."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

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
)
from .coordinator import YcbtRingCoordinator

PLATFORMS = [Platform.SENSOR]

type YcbtConfigEntry = ConfigEntry[YcbtRingCoordinator]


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
    coordinator = YcbtRingCoordinator(
        hass,
        address=address,
        name=entry.title,
        day_minutes=int(day),
        night_minutes=int(night),
        bedtime_start=str(bedtime_start),
        bedtime_end=str(bedtime_end),
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: YcbtConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
