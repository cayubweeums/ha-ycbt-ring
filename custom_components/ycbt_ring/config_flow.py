"""Config flow — manual MAC + optional Bluetooth discovery."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.device_registry import format_mac

from .const import (
    CONF_ADDRESS,
    CONF_BEDTIME_END,
    CONF_BEDTIME_START,
    CONF_FIRMWARE_BRANCH,
    CONF_FIRMWARE_CHANNEL,
    CONF_FIRMWARE_REPO,
    CONF_FIRMWARE_SOURCE,
    CONF_NIGHT_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL,
    DEFAULT_BEDTIME_END,
    DEFAULT_BEDTIME_START,
    DEFAULT_FIRMWARE_BRANCH,
    DEFAULT_FIRMWARE_CHANNEL,
    DEFAULT_FIRMWARE_SOURCE,
    DEFAULT_NAME,
    DEFAULT_NIGHT_SCAN_INTERVAL_MIN,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
    FIRMWARE_SOURCE_CUSTOM_REPO,
    FIRMWARE_SOURCE_STOCK_CDN,
    parse_hhmm,
)
from .firmware_channel import FirmwareChannelError, resolve_channel_index_url
from .ycbt_protocol import NAME_PREFIX, SERVICE

_HHMM = vol.All(str, vol.Match(r"^([01]?\d|2[0-3]):[0-5]\d$"))


def _is_ycbt_advertisement(discovery_info: bluetooth.BluetoothServiceInfoBleak) -> bool:
    name = (discovery_info.name or "").upper()
    if name.startswith(NAME_PREFIX):
        return True
    return SERVICE.lower() in {str(u).lower() for u in discovery_info.service_uuids}


class YcbtRingConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for YCBT Ring."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovery_info: bluetooth.BluetoothServiceInfoBleak | None = None

    async def async_step_bluetooth(
        self, discovery_info: bluetooth.BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle Bluetooth discovery."""
        if not _is_ycbt_advertisement(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(format_mac(discovery_info.address))
        self._abort_if_unique_id_configured()
        self._discovery_info = discovery_info
        self.context["title_placeholders"] = {
            "name": discovery_info.name or discovery_info.address
        }
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._discovery_info is not None
        if user_input is None:
            return self.async_show_form(
                step_id="bluetooth_confirm",
                description_placeholders={
                    "name": self._discovery_info.name or self._discovery_info.address
                },
            )
        return self.async_create_entry(
            title=self._discovery_info.name or DEFAULT_NAME,
            data={
                CONF_ADDRESS: format_mac(self._discovery_info.address),
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL_MIN,
            },
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            address = format_mac(user_input[CONF_ADDRESS])
            await self.async_set_unique_id(address)
            self._abort_if_unique_id_configured()
            title = (user_input.get(CONF_NAME) or DEFAULT_NAME).strip() or DEFAULT_NAME
            return self.async_create_entry(
                title=title,
                data={
                    CONF_ADDRESS: address,
                    CONF_SCAN_INTERVAL: int(
                        user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MIN)
                    ),
                },
            )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): str,
                    vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                    vol.Optional(
                        CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL_MIN
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=180)),
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> OptionsFlow:
        return YcbtRingOptionsFlow()


class YcbtRingOptionsFlow(OptionsFlow):
    """Options: day/night poll, bedtime window, optional CFW channel."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                parse_hhmm(user_input[CONF_BEDTIME_START])
                parse_hhmm(user_input[CONF_BEDTIME_END])
            except ValueError:
                errors["base"] = "invalid_time"
            else:
                source = user_input.get(CONF_FIRMWARE_SOURCE, DEFAULT_FIRMWARE_SOURCE)
                repo = str(user_input.get(CONF_FIRMWARE_REPO) or "").strip()
                branch = str(
                    user_input.get(CONF_FIRMWARE_BRANCH) or DEFAULT_FIRMWARE_BRANCH
                ).strip() or DEFAULT_FIRMWARE_BRANCH
                if source == FIRMWARE_SOURCE_CUSTOM_REPO:
                    try:
                        resolve_channel_index_url(repo, branch=branch)
                    except FirmwareChannelError as err:
                        errors[CONF_FIRMWARE_REPO] = err.code
                if not errors:
                    user_input[CONF_FIRMWARE_REPO] = repo
                    user_input[CONF_FIRMWARE_BRANCH] = branch
                    user_input[CONF_FIRMWARE_CHANNEL] = (
                        str(
                            user_input.get(CONF_FIRMWARE_CHANNEL)
                            or DEFAULT_FIRMWARE_CHANNEL
                        ).strip()
                        or DEFAULT_FIRMWARE_CHANNEL
                    )
                    return self.async_create_entry(title="", data=user_input)

        opts = self.config_entry.options
        data = self.config_entry.data
        day = opts.get(CONF_SCAN_INTERVAL, data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MIN))
        night = opts.get(CONF_NIGHT_SCAN_INTERVAL, DEFAULT_NIGHT_SCAN_INTERVAL_MIN)
        start = opts.get(CONF_BEDTIME_START, DEFAULT_BEDTIME_START)
        end = opts.get(CONF_BEDTIME_END, DEFAULT_BEDTIME_END)
        fw_source = opts.get(CONF_FIRMWARE_SOURCE, DEFAULT_FIRMWARE_SOURCE)
        fw_repo = opts.get(CONF_FIRMWARE_REPO, "")
        fw_channel = opts.get(CONF_FIRMWARE_CHANNEL, DEFAULT_FIRMWARE_CHANNEL)
        fw_branch = opts.get(CONF_FIRMWARE_BRANCH, DEFAULT_FIRMWARE_BRANCH)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=int(day)): vol.All(
                        vol.Coerce(int), vol.Range(min=5, max=180)
                    ),
                    vol.Required(CONF_NIGHT_SCAN_INTERVAL, default=int(night)): vol.All(
                        vol.Coerce(int), vol.Range(min=5, max=180)
                    ),
                    vol.Required(CONF_BEDTIME_START, default=str(start)): _HHMM,
                    vol.Required(CONF_BEDTIME_END, default=str(end)): _HHMM,
                    vol.Required(
                        CONF_FIRMWARE_SOURCE, default=str(fw_source)
                    ): vol.In(
                        [FIRMWARE_SOURCE_STOCK_CDN, FIRMWARE_SOURCE_CUSTOM_REPO]
                    ),
                    vol.Optional(CONF_FIRMWARE_REPO, default=str(fw_repo)): str,
                    vol.Optional(
                        CONF_FIRMWARE_CHANNEL, default=str(fw_channel)
                    ): str,
                    vol.Optional(
                        CONF_FIRMWARE_BRANCH, default=str(fw_branch)
                    ): str,
                }
            ),
            errors=errors,
        )
