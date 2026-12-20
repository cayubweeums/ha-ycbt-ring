"""Sensors for proven YCBT ring metrics."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPressure, UnitOfTime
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
        key="firmware",
        translation_key="firmware",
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
        key="sleep_score",
        translation_key="sleep_score",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="recovery_score",
        translation_key="recovery_score",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="sleep_avg_7d",
        translation_key="sleep_avg_7d",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="sleep_avg_14d",
        translation_key="sleep_avg_14d",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="overnight_rhr",
        translation_key="overnight_rhr",
        native_unit_of_measurement="bpm",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="overnight_hrv",
        translation_key="overnight_hrv",
        native_unit_of_measurement="ms",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="sleep_duration_hours",
        translation_key="sleep_duration_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="sleep_start",
        translation_key="sleep_start",
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    SensorEntityDescription(
        key="sleep_end",
        translation_key="sleep_end",
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    SensorEntityDescription(
        key="sleep_stage",
        translation_key="sleep_stage",
    ),
    SensorEntityDescription(
        key="sleep_stage_code",
        translation_key="sleep_stage_code",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_device_log_ok",
        translation_key="debug_device_log_ok",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_device_log_line_count",
        translation_key="debug_device_log_line_count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_in_progress",
        translation_key="debug_sleep_in_progress",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_start",
        translation_key="debug_sleep_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_duration_hours",
        translation_key="debug_sleep_duration_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_segment_count",
        translation_key="debug_sleep_segment_count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_in_progress_count",
        translation_key="debug_sleep_in_progress_count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_session_total",
        translation_key="debug_sleep_session_total",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sleep_history_bytes",
        translation_key="debug_sleep_history_bytes",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_sync_ok",
        translation_key="debug_sync_ok",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_last_error",
        translation_key="debug_last_error",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="debug_awaiting_finalize",
        translation_key="debug_awaiting_finalize",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="ble_source",
        translation_key="ble_source",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="ble_rssi",
        translation_key="ble_rssi",
        native_unit_of_measurement="dBm",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_sync",
        translation_key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_sync_attempt",
        translation_key="last_sync_attempt",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_sync_success",
        translation_key="last_sync_success",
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
        self._attr_native_value = data.get(key)
        if key == "sleep_duration_hours":
            self._attr_extra_state_attributes = data.get("sleep_extra") or {}
        elif key == "sleep_score":
            self._attr_extra_state_attributes = data.get("score_extra") or {}
        elif key == "recovery_score":
            self._attr_extra_state_attributes = data.get("recovery_extra") or {}
        elif key == "sleep_stage":
            attrs: dict[str, Any] = {}
            if data.get("sleep_stage_code") is not None:
                attrs["code"] = data.get("sleep_stage_code")
            if data.get("debug_device_log_stage_source"):
                attrs["source"] = data.get("debug_device_log_stage_source")
            if data.get("debug_device_log_stage_line"):
                attrs["device_log_line"] = data.get("debug_device_log_stage_line")
            if data.get("debug_device_log_s_count") is not None:
                attrs["s_count"] = data.get("debug_device_log_s_count")
            if data.get("debug_device_log_fsm_count") is not None:
                attrs["fsm_count"] = data.get("debug_device_log_fsm_count")
            self._attr_extra_state_attributes = attrs
        elif key == "debug_sleep_in_progress":
            self._attr_extra_state_attributes = data.get("debug_sleep_extra") or {}
