"""Firmware UpdateEntity — CDN check hourly; install gated until AE00 auth is in-tree."""

from __future__ import annotations

import logging
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from aiohttp import ClientTimeout

from homeassistant.components.update import (
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo, format_mac
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import YcbtConfigEntry
from .const import DOMAIN, FIRMWARE_CDN_CHECK_HOURS
from .coordinator import YcbtRingCoordinator
from .firmware_cdn import (
    DEFAULT_FIRMWARE_MODEL,
    FirmwareOffer,
    firmware_plist_url,
    is_newer,
    mac_gated_preview,
    offer_summary,
    parse_firmware_plist,
    select_firmware_offer,
)

_LOGGER = logging.getLogger(__name__)

FIRMWARE_UPDATE = UpdateEntityDescription(
    key="firmware",
    translation_key="firmware",
)

# Minimum battery % before starting a stock flash (OTA drains the pack).
MIN_FLASH_BATTERY_PCT = 30


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YcbtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([YcbtRingFirmwareUpdate(entry.runtime_data, FIRMWARE_UPDATE)])


class YcbtRingFirmwareUpdate(
    CoordinatorEntity[YcbtRingCoordinator], UpdateEntity
):
    """Compare installed YCBT firmware to the SmartHealth CDN offer."""

    _attr_has_entity_name = True
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(
        self,
        coordinator: YcbtRingCoordinator,
        description: UpdateEntityDescription,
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
        self._offer: FirmwareOffer | None = None
        self._plist: dict[str, str] | None = None
        self._cdn_checked_at: str | None = None
        self._cdn_error: str | None = None
        self._install_progress: int | None = None
        self._installing = False

    @property
    def installed_version(self) -> str | None:
        fw = (self.coordinator.data or {}).get("firmware")
        return str(fw) if fw else None

    @property
    def latest_version(self) -> str | None:
        if self._offer is not None:
            return self._offer.version
        return self.installed_version

    @property
    def in_progress(self) -> bool | None:
        return self._installing

    @property
    def update_percentage(self) -> int | float | None:
        return self._install_progress

    @property
    def release_url(self) -> str | None:
        return self._offer.url if self._offer else None

    @property
    def title(self) -> str | None:
        return f"{DEFAULT_FIRMWARE_MODEL} firmware"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self._plist or {}
        summary = (
            offer_summary(data, self.coordinator.address, self.installed_version)
            if data
            else {}
        )
        return {
            **summary,
            "cdn_checked_at": self._cdn_checked_at,
            "cdn_error": self._cdn_error,
            "firmware_model": DEFAULT_FIRMWARE_MODEL,
        }

    async def async_release_notes(self) -> str | None:
        installed = self.installed_version or "unknown"
        latest = self.latest_version or "unknown"
        lines = [
            f"Installed (YCBT 0x0200): **{installed}**",
            f"CDN offer for this MAC: **{latest}**",
        ]
        if self._offer:
            lines.append(f"Source: `{self._offer.source}`")
            lines.append(f"Package: `{self._offer.url}`")
        preview = mac_gated_preview(self._plist or {})
        if preview and (self._offer is None or preview.version != self._offer.version):
            allowlisted = (self.extra_state_attributes or {}).get("mac_allowlisted")
            lines.append(
                f"MAC-gated CDN package **{preview.version}** exists"
                f" (this MAC allowlisted={allowlisted})."
            )
        lines.append(
            "Install downloads the stock CDN zip and starts AE00 RCSP flash. "
            "Flash requires the native JieLi auth oracle; if that is not available "
            "in this Home Assistant environment, install stops after download."
        )
        lines.append(
            f"Preflight: battery ≥ {MIN_FLASH_BATTERY_PCT}%, ring near a Bluetooth "
            "adapter/proxy, confirm the exact MAC before flashing."
        )
        return "\n\n".join(lines)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_check_cdn,
                timedelta(hours=FIRMWARE_CDN_CHECK_HOURS),
            )
        )
        await self._async_check_cdn(None)

    @callback
    def _handle_coordinator_update(self) -> None:
        # Keep device card sw_version aligned whenever sync lands a new reading.
        self.coordinator.async_sync_sw_version()
        super()._handle_coordinator_update()

    async def _async_check_cdn(self, _now: Any) -> None:
        url = firmware_plist_url(DEFAULT_FIRMWARE_MODEL)
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(url, timeout=ClientTimeout(total=30)) as resp:
                resp.raise_for_status()
                text = await resp.text()
            data = parse_firmware_plist(text)
            self._plist = data
            self._offer = select_firmware_offer(data, self.coordinator.address)
            self._cdn_error = None
            self._cdn_checked_at = dt_util.utcnow().isoformat()
            _LOGGER.info(
                "firmware CDN check address=%s installed=%s offer=%s source=%s",
                self.coordinator.address,
                self.installed_version,
                self._offer.version if self._offer else None,
                self._offer.source if self._offer else None,
            )
        except Exception as err:
            self._cdn_error = str(err)[:240]
            _LOGGER.warning(
                "firmware CDN check failed for %s: %s",
                self.coordinator.address,
                self._cdn_error,
            )
        self.async_write_ha_state()

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Download CDN package; flash when AE00 auth is available."""
        del backup, kwargs  # HA API; unused
        if self._installing:
            raise HomeAssistantError("Firmware install already in progress")

        await self._async_check_cdn(None)
        offer = self._offer
        if offer is None:
            raise HomeAssistantError(
                "No CDN firmware offer for this MAC (empty general url and not "
                "on the MAC allowlist)."
            )

        installed = self.installed_version
        target = version or offer.version
        if installed and not is_newer(target, installed) and target != offer.version:
            raise HomeAssistantError(
                f"Refusing install: target {target} is not newer than {installed}"
            )

        battery = (self.coordinator.data or {}).get("battery")
        if battery is not None and int(battery) < MIN_FLASH_BATTERY_PCT:
            raise HomeAssistantError(
                f"Battery {battery}% is below the {MIN_FLASH_BATTERY_PCT}% flash "
                "preflight — charge the ring (or leave it in the case) first."
            )

        self._installing = True
        self._install_progress = 0
        self.async_write_ha_state()
        try:
            ufw_path = await self._async_download_ufw(offer)
            self._install_progress = 10
            self.async_write_ha_state()
            await self._async_flash_ufw(ufw_path, offer)
        finally:
            self._installing = False
            self._install_progress = None
            self.async_write_ha_state()

    async def _async_download_ufw(self, offer: FirmwareOffer) -> Path:
        """Download CDN zip and extract update.ufw into HA storage."""
        storage = Path(self.hass.config.path(".storage", DOMAIN, "firmware"))
        storage.mkdir(parents=True, exist_ok=True)
        zip_path = storage / f"{DEFAULT_FIRMWARE_MODEL}-{offer.version}.zip"
        ufw_path = storage / f"{DEFAULT_FIRMWARE_MODEL}-{offer.version}.ufw"

        session = async_get_clientsession(self.hass)
        _LOGGER.info("downloading firmware %s -> %s", offer.url, zip_path)
        async with session.get(offer.url, timeout=ClientTimeout(total=120)) as resp:
            resp.raise_for_status()
            zip_path.write_bytes(await resp.read())

        with zipfile.ZipFile(zip_path) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".ufw")]
            if not names:
                raise HomeAssistantError(
                    f"CDN zip has no .ufw member: {zip_path.name}"
                )
            with zf.open(names[0]) as src, ufw_path.open("wb") as dst:
                dst.write(src.read())
        _LOGGER.info("extracted %s (%s bytes)", ufw_path, ufw_path.stat().st_size)
        return ufw_path

    async def _async_flash_ufw(self, ufw_path: Path, offer: FirmwareOffer) -> None:
        """AE00 RCSP flash — requires native auth oracle (not yet bundled)."""
        # shortcut: flash path needs portable function_E1test; download is real,
        # when to upgrade: ship native/shim auth + dual-pass OTA client in-tree
        raise HomeAssistantError(
            f"Downloaded stock {offer.version} to {ufw_path}, but in-HA AE00 "
            "flash is not enabled yet (JieLi RCSP mutual auth needs the native "
            "oracle, which is not portable into this integration build). Use the "
            "host flasher with --i-confirm-flash and this exact MAC, or wait for "
            "the follow-up that bundles OTA."
        )
