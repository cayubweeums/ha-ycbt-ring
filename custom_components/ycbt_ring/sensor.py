"""Sensors for proven YCBT ring metrics."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPressure
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo, format_mac
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import YcbtConfigEntry
from .const import DOMAIN
from .coordinator import YcbtRingCoordinator

SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="battery",
        translation_key="battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="steps",
        translation_key="steps",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="heart_rate",
        translation_key="heart_rate",
        native_unit_of_measurement="bpm",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="spo2",
        translation_key="spo2",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="blood_pressure_systolic",
        translation_key="blood_pressure_systolic",
        native_unit_of_measurement=UnitOfPressure.MMHG,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="blood_pressure_diastolic",
        translation_key="blood_pressure_diastolic",
        native_unit_of_measurement=UnitOfPressure.MMHG,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="hrv",
        translation_key="hrv",
        native_unit_of_measurement="ms",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="last_sync",
        translation_key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YcbtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        YcbtRingSensor(coordinator, description) for description in SENSORS
    )


class YcbtRingSensor(CoordinatorEntity[YcbtRingCoordinator], SensorEntity):
    """One metric from the ring."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: YcbtRingCoordinator,
        description: SensorEntityDescription,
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

    @callback
    def _handle_coordinator_update(self) -> None:
        self._apply_data()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._apply_data()

    def _apply_data(self) -> None:
        data = self.coordinator.data or {}
        key = self.entity_description.key
        value = data.get(key)
        if key == "last_sync":
            self._attr_native_value = value
        else:
            self._attr_native_value = value
        fw = data.get("firmware")
        if fw:
            info = dict(self._attr_device_info or {})
            info["sw_version"] = str(fw)
            self._attr_device_info = DeviceInfo(**info)
