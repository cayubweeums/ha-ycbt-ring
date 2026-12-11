"""Manual sync button for YCBT Ring."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo, format_mac
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import YcbtConfigEntry
from .const import DOMAIN
from .coordinator import YcbtRingCoordinator

SYNC_NOW = ButtonEntityDescription(
    key="sync_now",
    translation_key="sync_now",
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YcbtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([YcbtRingSyncButton(entry.runtime_data, SYNC_NOW)])


class YcbtRingSyncButton(CoordinatorEntity[YcbtRingCoordinator], ButtonEntity):
    """Force an immediate coordinator refresh."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: YcbtRingCoordinator,
        description: ButtonEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        address = format_mac(coordinator.address)
        self._attr_unique_id = f"{address}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            name=coordinator.device_name,
            manufacturer="YCBT",
            model="Smart Ring",
            connections={("bluetooth", address)},
        )

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()
