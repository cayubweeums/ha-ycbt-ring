"""Firmware UpdateEntity — stock CDN or custom firmware.json channel."""

from __future__ import annotations

import hashlib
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
from .const import (
    CONF_FIRMWARE_BRANCH,
    CONF_FIRMWARE_CHANNEL,
    CONF_FIRMWARE_REPO,
    CONF_FIRMWARE_SOURCE,
    DEFAULT_FIRMWARE_BRANCH,
    DEFAULT_FIRMWARE_CHANNEL,
    DEFAULT_FIRMWARE_SOURCE,
    DOMAIN,
    FIRMWARE_CDN_CHECK_HOURS,
    FIRMWARE_SOURCE_CUSTOM_REPO,
    FIRMWARE_SOURCE_STOCK_CDN,
)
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
from .ae00_auth import AuthUnavailableError
from .ae00_flash import async_flash_ufw
from .ae00_ota import OtaError
from .firmware_channel import (
    ChannelOffer,
    FirmwareChannelError,
    channel_summary,
    parse_firmware_channel,
    resolve_channel_index_url,
    select_channel_offer,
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
    async_add_entities([YcbtRingFirmwareUpdate(entry, FIRMWARE_UPDATE)])


class YcbtRingFirmwareUpdate(
    CoordinatorEntity[YcbtRingCoordinator], UpdateEntity
):
    """Compare installed YCBT firmware to CDN or a custom firmware.json channel."""

    _attr_has_entity_name = True
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(
        self,
        entry: YcbtConfigEntry,
        description: UpdateEntityDescription,
    ) -> None:
        coordinator = entry.runtime_data
        super().__init__(coordinator)
        self._entry = entry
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
        self._cdn_offer: FirmwareOffer | None = None
        self._channel_offer: ChannelOffer | None = None
        self._plist: dict[str, str] | None = None
        self._channel_doc: dict[str, Any] | None = None
        self._index_url: str | None = None
        self._checked_at: str | None = None
        self._check_error: str | None = None
        self._error_code: str | None = None
        self._install_phase: str | None = None
        self._install_progress: int | None = None
        self._installing = False

    def _options(self) -> dict[str, Any]:
        return dict(self._entry.options)

    @property
    def _firmware_source(self) -> str:
        return str(
            self._options().get(CONF_FIRMWARE_SOURCE, DEFAULT_FIRMWARE_SOURCE)
            or DEFAULT_FIRMWARE_SOURCE
        )

    @property
    def _firmware_channel(self) -> str:
        return str(
            self._options().get(CONF_FIRMWARE_CHANNEL, DEFAULT_FIRMWARE_CHANNEL)
            or DEFAULT_FIRMWARE_CHANNEL
        )

    @property
    def installed_version(self) -> str | None:
        fw = (self.coordinator.data or {}).get("firmware")
        return str(fw) if fw else None

    @property
    def latest_version(self) -> str | None:
        if self._firmware_source == FIRMWARE_SOURCE_CUSTOM_REPO:
            if self._channel_offer is not None:
                return self._channel_offer.version
            return self.installed_version
        if self._cdn_offer is not None:
            return self._cdn_offer.version
        return self.installed_version

    @property
    def in_progress(self) -> bool | None:
        return self._installing

    @property
    def update_percentage(self) -> int | float | None:
        return self._install_progress

    @property
    def release_url(self) -> str | None:
        if self._firmware_source == FIRMWARE_SOURCE_CUSTOM_REPO:
            return self._channel_offer.ufw_url if self._channel_offer else None
        return self._cdn_offer.url if self._cdn_offer else None

    @property
    def title(self) -> str | None:
        if self._firmware_source == FIRMWARE_SOURCE_CUSTOM_REPO:
            return f"{DEFAULT_FIRMWARE_MODEL} custom firmware"
        return f"{DEFAULT_FIRMWARE_MODEL} firmware"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        source = self._firmware_source
        base: dict[str, Any] = {
            "firmware_source": source,
            "firmware_model": DEFAULT_FIRMWARE_MODEL,
            "cdn_checked_at": self._checked_at,
            "cdn_error": self._check_error,
            "firmware_error_code": self._error_code,
            "firmware_install_phase": self._install_phase,
        }
        if source == FIRMWARE_SOURCE_CUSTOM_REPO:
            summary = (
                channel_summary(
                    self._channel_doc or {"releases": []},
                    channel=self._firmware_channel,
                    installed=self.installed_version,
                    index_url=self._index_url,
                )
                if self._channel_doc is not None
                else {
                    "firmware_source": FIRMWARE_SOURCE_CUSTOM_REPO,
                    "firmware_channel": self._firmware_channel,
                    "firmware_index_url": self._index_url,
                }
            )
            return {**base, **summary}
        data = self._plist or {}
        summary = (
            offer_summary(data, self.coordinator.address, self.installed_version)
            if data
            else {}
        )
        return {**base, **summary}

    async def async_release_notes(self) -> str | None:
        installed = self.installed_version or "unknown"
        latest = self.latest_version or "unknown"
        lines = [
            f"Installed (YCBT 0x0200): **{installed}**",
            f"Latest offer: **{latest}**",
            f"Source: `{self._firmware_source}`",
        ]
        if self._firmware_source == FIRMWARE_SOURCE_CUSTOM_REPO:
            lines.append(f"Channel: `{self._firmware_channel}`")
            if self._index_url:
                lines.append(f"Index: `{self._index_url}`")
            if self._channel_offer:
                lines.append(f"Package: `{self._channel_offer.ufw_url}`")
                lines.append(f"SHA-256: `{self._channel_offer.ufw_sha256}`")
                if self._channel_offer.notes:
                    lines.append(self._channel_offer.notes)
                if self._channel_offer.features:
                    lines.append(
                        "Features: "
                        + ", ".join(f"`{f}`" for f in self._channel_offer.features)
                    )
            lines.append(
                "Contract: see docs/FIRMWARE-CHANNEL.md in the integration repo."
            )
        else:
            lines[1] = f"CDN offer for this MAC: **{latest}**"
            if self._cdn_offer:
                lines.append(f"CDN source: `{self._cdn_offer.source}`")
                lines.append(f"Package: `{self._cdn_offer.url}`")
            preview = mac_gated_preview(self._plist or {})
            if preview and (
                self._cdn_offer is None or preview.version != self._cdn_offer.version
            ):
                allowlisted = (self.extra_state_attributes or {}).get("mac_allowlisted")
                lines.append(
                    f"MAC-gated CDN package **{preview.version}** exists"
                    f" (this MAC allowlisted={allowlisted})."
                )
        lines.append(
            "Install downloads the package, verifies integrity when a SHA is "
            "published, then starts AE00 RCSP flash. Flash requires the native "
            "JieLi auth oracle; if that is not available in this Home Assistant "
            "environment, install stops after a verified download."
        )
        min_batt = (
            self._channel_offer.min_battery_pct
            if self._channel_offer is not None
            else MIN_FLASH_BATTERY_PCT
        )
        lines.append(
            f"Preflight: battery ≥ {min_batt}%, ring near a Bluetooth "
            "adapter/proxy, confirm the exact MAC before flashing."
        )
        return "\n\n".join(lines)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_check_firmware,
                timedelta(hours=FIRMWARE_CDN_CHECK_HOURS),
            )
        )
        await self._async_check_firmware(None)

    @callback
    def _handle_coordinator_update(self) -> None:
        self.coordinator.async_sync_sw_version()
        super()._handle_coordinator_update()

    def _set_phase(self, phase: str | None, progress: int | None = None) -> None:
        self._install_phase = phase
        if progress is not None:
            self._install_progress = progress
        self.async_write_ha_state()

    async def _async_check_firmware(self, _now: Any) -> None:
        if self._firmware_source == FIRMWARE_SOURCE_CUSTOM_REPO:
            await self._async_check_custom_channel()
        else:
            await self._async_check_cdn()

    async def _async_check_cdn(self) -> None:
        url = firmware_plist_url(DEFAULT_FIRMWARE_MODEL)
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(url, timeout=ClientTimeout(total=30)) as resp:
                resp.raise_for_status()
                text = await resp.text()
            data = parse_firmware_plist(text)
            self._plist = data
            self._cdn_offer = select_firmware_offer(data, self.coordinator.address)
            self._channel_offer = None
            self._channel_doc = None
            self._index_url = None
            self._check_error = None
            self._error_code = None
            self._checked_at = dt_util.utcnow().isoformat()
            _LOGGER.info(
                "firmware CDN check address=%s installed=%s offer=%s source=%s",
                self.coordinator.address,
                self.installed_version,
                self._cdn_offer.version if self._cdn_offer else None,
                self._cdn_offer.source if self._cdn_offer else None,
            )
        except Exception as err:
            self._check_error = str(err)[:240]
            self._error_code = "cdn_check_failed"
            _LOGGER.warning(
                "firmware CDN check failed for %s: %s",
                self.coordinator.address,
                self._check_error,
            )
        self.async_write_ha_state()

    async def _async_check_custom_channel(self) -> None:
        opts = self._options()
        repo = str(opts.get(CONF_FIRMWARE_REPO) or "").strip()
        branch = str(
            opts.get(CONF_FIRMWARE_BRANCH) or DEFAULT_FIRMWARE_BRANCH
        ).strip() or DEFAULT_FIRMWARE_BRANCH
        channel = self._firmware_channel
        session = async_get_clientsession(self.hass)
        try:
            index_url = resolve_channel_index_url(repo, branch=branch)
            self._index_url = index_url
            async with session.get(index_url, timeout=ClientTimeout(total=30)) as resp:
                resp.raise_for_status()
                text = await resp.text()
            data = parse_firmware_channel(text)
            offer = select_channel_offer(
                data, channel=channel, installed=self.installed_version
            )
            self._channel_doc = data
            self._channel_offer = offer
            self._cdn_offer = None
            self._plist = None
            self._check_error = None
            self._error_code = None if offer else "channel_empty"
            self._checked_at = dt_util.utcnow().isoformat()
            _LOGGER.info(
                "firmware channel check address=%s channel=%s installed=%s "
                "offer=%s index=%s",
                self.coordinator.address,
                channel,
                self.installed_version,
                offer.version if offer else None,
                index_url,
            )
        except FirmwareChannelError as err:
            self._check_error = err.message[:240]
            self._error_code = err.code
            _LOGGER.warning(
                "firmware channel check failed for %s: %s (%s)",
                self.coordinator.address,
                err.code,
                self._check_error,
            )
        except Exception as err:
            self._check_error = str(err)[:240]
            self._error_code = "channel_check_failed"
            _LOGGER.warning(
                "firmware channel check failed for %s: %s",
                self.coordinator.address,
                self._check_error,
            )
        self.async_write_ha_state()

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Download package; verify; flash when AE00 auth is available."""
        del backup, kwargs  # HA API; unused
        if self._installing:
            self._error_code = "flash_in_progress"
            raise HomeAssistantError("Firmware install already in progress")

        self._installing = True
        self._error_code = None
        self._set_phase("check", 0)
        flashed = False
        try:
            async with self.coordinator.async_ota_session():
                await self._async_check_firmware(None)
                if self._firmware_source == FIRMWARE_SOURCE_CUSTOM_REPO:
                    await self._async_install_custom(version)
                else:
                    await self._async_install_cdn(version)
                flashed = True
        except HomeAssistantError as err:
            self._set_phase("error")
            if not self._error_code:
                self._error_code = "install_failed"
            self._check_error = str(err)[:240]
            raise
        finally:
            self._installing = False
            if self._install_phase != "error":
                self._install_phase = None
            self._install_progress = None
            self.async_write_ha_state()

        if flashed:
            # Refresh installed version from the ring when it returns to app mode.
            try:
                await self.coordinator.async_request_refresh()
            except Exception:  # noqa: BLE001 — flash already succeeded
                _LOGGER.debug("post-flash coordinator refresh failed", exc_info=True)

    async def _async_install_cdn(self, version: str | None) -> None:
        offer = self._cdn_offer
        if offer is None:
            self._error_code = "offer_missing"
            raise HomeAssistantError(
                "No CDN firmware offer for this MAC (empty general url and not "
                "on the MAC allowlist)."
            )

        installed = self.installed_version
        target = version or offer.version
        if installed and not is_newer(target, installed) and target != offer.version:
            self._error_code = "offer_missing"
            raise HomeAssistantError(
                f"Refusing install: target {target} is not newer than {installed}"
            )

        battery = (self.coordinator.data or {}).get("battery")
        if battery is not None and int(battery) < MIN_FLASH_BATTERY_PCT:
            self._error_code = "battery_low"
            raise HomeAssistantError(
                f"Battery {battery}% is below the {MIN_FLASH_BATTERY_PCT}% flash "
                "preflight — charge the ring (or leave it in the case) first."
            )

        self._set_phase("download", 5)
        ufw_path = await self._async_download_cdn_ufw(offer)
        self._set_phase("verify", 40)
        await self._async_flash_ufw(ufw_path, label=f"stock {offer.version}")

    async def _async_install_custom(self, version: str | None) -> None:
        offer = self._channel_offer
        if offer is None:
            self._error_code = self._error_code or "offer_missing"
            raise HomeAssistantError(
                "No custom firmware offer on the selected channel. "
                "Check Configure → firmware repo / channel and firmware.json."
            )

        installed = self.installed_version
        target = version or offer.version
        if installed and not is_newer(target, installed) and target != offer.version:
            self._error_code = "offer_missing"
            raise HomeAssistantError(
                f"Refusing install: target {target} is not newer than {installed}"
            )

        min_batt = offer.min_battery_pct or MIN_FLASH_BATTERY_PCT
        battery = (self.coordinator.data or {}).get("battery")
        if battery is not None and int(battery) < min_batt:
            self._error_code = "battery_low"
            raise HomeAssistantError(
                f"Battery {battery}% is below the {min_batt}% flash "
                "preflight — charge the ring (or leave it in the case) first."
            )

        self._set_phase("download", 5)
        ufw_path = await self._async_download_channel_ufw(offer)
        self._set_phase("verify", 50)
        await self._async_flash_ufw(ufw_path, label=f"CFW {offer.version}")

    async def _async_download_cdn_ufw(self, offer: FirmwareOffer) -> Path:
        """Download CDN zip and extract update.ufw into HA storage."""
        storage = Path(self.hass.config.path(".storage", DOMAIN, "firmware"))
        zip_path = storage / f"{DEFAULT_FIRMWARE_MODEL}-{offer.version}.zip"
        ufw_path = storage / f"{DEFAULT_FIRMWARE_MODEL}-{offer.version}.ufw"

        session = async_get_clientsession(self.hass)
        _LOGGER.info("downloading firmware %s -> %s", offer.url, zip_path)
        try:
            async with session.get(offer.url, timeout=ClientTimeout(total=120)) as resp:
                resp.raise_for_status()
                zip_bytes = await resp.read()
        except Exception as err:
            self._error_code = "download_failed"
            raise HomeAssistantError(f"CDN download failed: {err}") from err

        def _extract_cdn_zip() -> int:
            storage.mkdir(parents=True, exist_ok=True)
            zip_path.write_bytes(zip_bytes)
            with zipfile.ZipFile(zip_path) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".ufw")]
                if not names:
                    raise ValueError(f"CDN zip has no .ufw member: {zip_path.name}")
                with zf.open(names[0]) as src, ufw_path.open("wb") as dst:
                    dst.write(src.read())
            return ufw_path.stat().st_size

        self._set_phase("download", 25)
        try:
            ufw_size = await self.hass.async_add_executor_job(_extract_cdn_zip)
        except ValueError as err:
            self._error_code = "download_failed"
            raise HomeAssistantError(str(err)) from err
        except Exception as err:
            self._error_code = "download_failed"
            raise HomeAssistantError(f"CDN zip extract failed: {err}") from err
        _LOGGER.info("extracted %s (%s bytes)", ufw_path, ufw_size)
        return ufw_path

    async def _async_download_channel_ufw(self, offer: ChannelOffer) -> Path:
        """Download a channel .ufw and verify sha256 (+ optional size)."""
        storage = Path(self.hass.config.path(".storage", DOMAIN, "firmware"))
        safe_ver = offer.version.replace("/", "_")
        ufw_path = storage / f"{DEFAULT_FIRMWARE_MODEL}-cfw-{safe_ver}.ufw"

        session = async_get_clientsession(self.hass)
        _LOGGER.info(
            "downloading CFW %s -> %s (expect sha256=%s)",
            offer.ufw_url,
            ufw_path,
            offer.ufw_sha256,
        )
        try:
            async with session.get(
                offer.ufw_url, timeout=ClientTimeout(total=180)
            ) as resp:
                resp.raise_for_status()
                payload = await resp.read()
        except Exception as err:
            self._error_code = "download_failed"
            raise HomeAssistantError(f"CFW download failed: {err}") from err

        self._set_phase("download", 35)
        digest = hashlib.sha256(payload).hexdigest()
        if digest.lower() != offer.ufw_sha256.lower():
            self._error_code = "sha256_mismatch"
            raise HomeAssistantError(
                f"CFW SHA-256 mismatch: got {digest}, expected {offer.ufw_sha256}"
            )
        if offer.size is not None and len(payload) != int(offer.size):
            self._error_code = "size_mismatch"
            raise HomeAssistantError(
                f"CFW size mismatch: got {len(payload)} bytes, expected {offer.size}"
            )

        def _write_ufw() -> None:
            storage.mkdir(parents=True, exist_ok=True)
            ufw_path.write_bytes(payload)

        await self.hass.async_add_executor_job(_write_ufw)
        _LOGGER.info(
            "verified CFW %s (%s bytes, sha256 ok)", ufw_path, len(payload)
        )
        return ufw_path

    async def _async_flash_ufw(self, ufw_path: Path, *, label: str) -> None:
        """AE00 RCSP dual-pass flash (pure-Python E1 or BYO libjl_ota_auth.so)."""
        def _stat_size() -> int:
            return ufw_path.stat().st_size if ufw_path.is_file() else 0

        ufw_size = await self.hass.async_add_executor_job(_stat_size)
        if ufw_size < 64:
            self._error_code = "download_failed"
            raise HomeAssistantError(
                f"Refusing flash: verified UFW missing or too small at {ufw_path}"
            )

        self._set_phase("flash", 55)
        _LOGGER.info(
            "ae00 flash start label=%s path=%s bytes=%s address=%s",
            label,
            ufw_path,
            ufw_size,
            self.coordinator.address,
        )

        def _progress(sent: int, total: int) -> None:
            if total <= 0:
                return
            # Map transfer into 55–95% of the UpdateEntity progress bar.
            pct = 55 + int(40 * min(sent, total) / total)
            self._set_phase("flash", min(pct, 95))

        try:
            if self.coordinator.ota_active:
                result = await async_flash_ufw(
                    self.hass,
                    address=self.coordinator.address,
                    ufw_path=ufw_path,
                    progress_cb=_progress,
                )
            else:
                async with self.coordinator.async_ota_session():
                    result = await async_flash_ufw(
                        self.hass,
                        address=self.coordinator.address,
                        ufw_path=ufw_path,
                        progress_cb=_progress,
                    )
        except AuthUnavailableError as err:
            self._error_code = err.code
            raise HomeAssistantError(str(err)) from err
        except OtaError as err:
            self._error_code = "flash_failed"
            raise HomeAssistantError(
                f"AE00 flash failed for {label}: {err}. Error code: flash_failed."
            ) from err
        except HomeAssistantError:
            raise
        except Exception as err:
            self._error_code = "flash_failed"
            raise HomeAssistantError(
                f"AE00 flash failed for {label}: {err}. Error code: flash_failed."
            ) from err

        self._set_phase("done", 100)
        self._error_code = None
        _LOGGER.info(
            "ae00 flash done label=%s result=%s address=%s",
            label,
            result,
            self.coordinator.address,
        )
