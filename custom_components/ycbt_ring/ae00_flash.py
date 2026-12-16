"""HA-facing AE00 dual-pass flash entrypoint (scan-before-connect via HA BT)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .ae00_auth import AuthUnavailableError, resolve_auth_backend
from .ae00_ota import AnytoneBtOta, OtaError, mac_plus_one

_LOGGER = logging.getLogger(__name__)


async def _wait_for_adv(
    hass: HomeAssistant, address: str, *, timeout: float = 25.0
) -> Any:
    """Poll HA scanners until the MAC is seen (scan-before-connect)."""
    addr = address.upper()
    deadline = asyncio.get_running_loop().time() + timeout
    last_info_fn = getattr(bluetooth, "async_last_service_info", None)
    while asyncio.get_running_loop().time() < deadline:
        ble = bluetooth.async_ble_device_from_address(hass, addr, connectable=True)
        if ble is not None:
            rssi = getattr(ble, "rssi", None)
            source = None
            if callable(last_info_fn):
                info = last_info_fn(hass, addr, connectable=True)
                if info is not None:
                    rssi = getattr(info, "rssi", rssi)
                    source = getattr(info, "source", None)
            _LOGGER.info(
                "ae00 ADV found address=%s rssi=%s source=%s", addr, rssi, source
            )
            return ble
        await asyncio.sleep(0.4)
    raise OtaError(f"not advertising: {address}")


def _read_ufw_bytes(ufw_path: Path) -> bytes:
    if not ufw_path.is_file():
        raise OtaError(f"missing ufw: {ufw_path}")
    return ufw_path.read_bytes()


async def async_flash_ufw(
    hass: HomeAssistant,
    *,
    address: str,
    ufw_path: Path,
    progress_cb: Callable[[int, int], None] | None = None,
    transfer_timeout: float = 600.0,
) -> str:
    """Flash a verified CDN-shaped .ufw over AE00 (dual-pass).

    Raises AuthUnavailableError when no E1 backend matches the host vector.
    Raises OtaError on protocol / link failure.
    """
    executor = getattr(hass, "async_add_executor_job", None)
    if callable(executor):
        ufw = await executor(_read_ufw_bytes, ufw_path)
    else:
        ufw = _read_ufw_bytes(ufw_path)
    if len(ufw) < 64:
        raise OtaError("ufw file too small to be valid")

    config_dir = hass.config.path()
    backend = resolve_auth_backend(config_dir)
    app_address = address.upper()
    loader_address = mac_plus_one(app_address)

    def _log(msg: str) -> None:
        _LOGGER.info("ae00 flash %s", msg)

    async def _find_device(addr: str, timeout: float = 8.0) -> Any:
        try:
            return await _wait_for_adv(hass, addr, timeout=timeout)
        except OtaError:
            return None

    ota: AnytoneBtOta | None = None

    async def _connect(address_or_device: Any) -> Any:
        if hasattr(address_or_device, "address"):
            ble_device = address_or_device
            addr = str(ble_device.address).upper()
        else:
            addr = str(address_or_device).upper()
            ble_device = await _wait_for_adv(hass, addr, timeout=25.0)
        name = getattr(ble_device, "name", None) or addr
        _log(f"establish_connection {addr} name={name}")
        client = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            name,
            disconnected_callback=lambda c: ota.on_disconnect(c) if ota is not None else None,
            max_attempts=4,
            ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                hass, addr, connectable=True
            ),
        )
        return client

    ota = AnytoneBtOta(
        auth_backend=backend,
        use_auth=True,
        write_without_response=False,
        log_cb=_log,
        connect_fn=_connect,
        find_device_fn=_find_device,
    )

    def _progress(sent: int, total: int) -> None:
        if progress_cb is not None:
            progress_cb(sent, total)

    _log(
        f"start address={app_address} loader={loader_address} "
        f"ufw={ufw_path.name} bytes={len(ufw)} auth={backend.name}"
    )
    try:
        # Scan-before-connect: never GATT on a stale empty address.
        await asyncio.sleep(0.5)
        ble = await _wait_for_adv(hass, app_address, timeout=30.0)
        await asyncio.sleep(1.0)  # let scanner settle before GATT
        await ota.connect(ble)
        _log("connect+auth done — entering upgrade()")
        result = await ota.upgrade(
            ufw, progress_cb=_progress, transfer_timeout=transfer_timeout
        )
        _log(f"upgrade result: {result}")
        return result
    finally:
        try:
            await ota.disconnect()
        except Exception:  # noqa: BLE001 — flash teardown must not mask OTA error
            _LOGGER.debug("ae00 disconnect after flash raised", exc_info=True)


__all__ = [
    "AuthUnavailableError",
    "OtaError",
    "async_flash_ufw",
    "mac_plus_one",
]
