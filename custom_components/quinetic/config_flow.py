"""Config flow and options flow for Quinetic RF integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .const import (
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    CONF_PAIRING_TIMEOUT,
    CONF_POLL_INTERVAL,
    CONF_PROXY_SENSOR,
    DEFAULT_PAIRING_TIMEOUT,
    DEFAULT_POLL_INTERVAL,
    DEVICE_TYPE_NAMES,
    DEVICE_TYPE_RELAY,
    DOMAIN,
)
from .protocol import format_device_id

_LOGGER = logging.getLogger(__name__)


class QuineticConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Quinetic RF."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize flow state."""
        self._hub_data: dict[str, Any] = {}
        self._devices: list[dict[str, Any]] = []

    def _find_default_proxy_sensor(self) -> str | None:
        """Return an existing ESPHome Quinetic Last Packet sensor entity_id if present."""
        for state in self.hass.states.async_all("sensor"):
            if state.entity_id.endswith("_quinetic_last_packet"):
                return state.entity_id
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: Select the ESPHome CC1101 Quinetic proxy sensor and options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._hub_data = {
                CONF_PROXY_SENSOR: user_input.get(CONF_PROXY_SENSOR, ""),
                CONF_POLL_INTERVAL: int(user_input.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)),
                CONF_PAIRING_TIMEOUT: int(
                    user_input.get(CONF_PAIRING_TIMEOUT, DEFAULT_PAIRING_TIMEOUT)
                ),
            }
            return await self.async_step_device_menu()

        default_sensor = self._find_default_proxy_sensor()
        sensor_key = (
            vol.Required(CONF_PROXY_SENSOR, default=default_sensor)
            if default_sensor
            else vol.Required(CONF_PROXY_SENSOR)
        )

        data_schema = vol.Schema(
            {
                sensor_key: selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", integration="esphome")
                ),
                vol.Optional(
                    CONF_POLL_INTERVAL, default=DEFAULT_POLL_INTERVAL
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=3600,
                        step=5,
                        unit_of_measurement="seconds",
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_device_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu allowing user to add devices manually or finish setup."""
        return self.async_show_menu(
            step_id="device_menu",
            menu_options=["manual_add", "finish"],
        )

    async def async_step_manual_add(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step to add a device manually by entering its Device ID."""
        errors: dict[str, str] = {}

        if user_input is not None:
            raw_id = user_input.get(CONF_DEVICE_ID, "").strip()
            if not raw_id:
                errors[CONF_DEVICE_ID] = "invalid_device_id"
            else:
                clean_id = format_device_id(raw_id)
                dev_type = user_input.get(CONF_DEVICE_TYPE, DEVICE_TYPE_RELAY)
                dev_name = user_input.get(
                    CONF_DEVICE_NAME, f"Quinetic {dev_type.capitalize()} {clean_id[-4:]}"
                )

                self._devices.append({
                    CONF_DEVICE_ID: clean_id,
                    CONF_DEVICE_TYPE: dev_type,
                    CONF_DEVICE_NAME: dev_name,
                })
                return await self.async_step_device_menu()

        data_schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_ID): selector.TextSelector(),
                vol.Required(
                    CONF_DEVICE_TYPE, default=DEVICE_TYPE_RELAY
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=k, label=v)
                            for k, v in DEVICE_TYPE_NAMES.items()
                        ]
                    )
                ),
                vol.Optional(
                    CONF_DEVICE_NAME, default="Quinetic Device"
                ): selector.TextSelector(),
            }
        )

        return self.async_show_form(
            step_id="manual_add",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Finish configuration and create config entry."""
        final_data = dict(self._hub_data)
        final_data[CONF_DEVICES] = self._devices

        return self.async_create_entry(
            title=f"Quinetic RF ({self._hub_data.get(CONF_PROXY_SENSOR, 'Hub')})",
            data=final_data,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return QuineticOptionsFlowHandler()


class QuineticOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for Quinetic RF."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Present options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "start_pairing", "add_device", "remove_device"],
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure general settings (polling interval)."""
        if user_input is not None:
            cleaned = dict(user_input)
            if CONF_POLL_INTERVAL in cleaned:
                cleaned[CONF_POLL_INTERVAL] = int(cleaned[CONF_POLL_INTERVAL])
            return self.async_create_entry(title="", data=cleaned)

        current_poll = int(
            self.config_entry.options.get(
                CONF_POLL_INTERVAL,
                self.config_entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
            )
        )

        data_schema = vol.Schema(
            {
                vol.Required(CONF_POLL_INTERVAL, default=current_poll): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=3600,
                        step=5,
                        unit_of_measurement="seconds",
                    )
                ),
            }
        )

        return self.async_show_form(step_id="settings", data_schema=data_schema)

    async def async_step_start_pairing(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Trigger 5-toggle pairing mode from Options."""
        coordinator = self.hass.data[DOMAIN][self.config_entry.entry_id]["coordinator"]
        coordinator.start_pairing_mode()

        return self.async_abort(reason="pairing_started")

    async def async_step_add_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manually add a device through Options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            dev_id = format_device_id(user_input[CONF_DEVICE_ID])
            dev_type = user_input[CONF_DEVICE_TYPE]
            dev_name = user_input.get(CONF_DEVICE_NAME, f"Quinetic {dev_type.capitalize()} {dev_id[-4:]}")

            devices = list(self.config_entry.data.get(CONF_DEVICES, []))
            devices.append({
                CONF_DEVICE_ID: dev_id,
                CONF_DEVICE_TYPE: dev_type,
                CONF_DEVICE_NAME: dev_name,
            })

            new_data = dict(self.config_entry.data)
            new_data[CONF_DEVICES] = devices
            self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
            return self.async_create_entry(title="", data=dict(self.config_entry.options))

        data_schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_ID): selector.TextSelector(),
                vol.Required(CONF_DEVICE_TYPE, default=DEVICE_TYPE_RELAY): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=k, label=v)
                            for k, v in DEVICE_TYPE_NAMES.items()
                        ]
                    )
                ),
                vol.Optional(CONF_DEVICE_NAME, default="Quinetic Device"): selector.TextSelector(),
            }
        )

        return self.async_show_form(step_id="add_device", data_schema=data_schema, errors=errors)

    async def async_step_remove_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remove a configured device."""
        devices = self.config_entry.data.get(CONF_DEVICES, [])
        if not devices:
            return self.async_abort(reason="no_devices")

        if user_input is not None:
            remove_id = user_input[CONF_DEVICE_ID]
            updated_devices = [
                d for d in devices if format_device_id(d[CONF_DEVICE_ID]) != remove_id
            ]
            new_data = dict(self.config_entry.data)
            new_data[CONF_DEVICES] = updated_devices
            self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
            return self.async_create_entry(title="", data=dict(self.config_entry.options))

        device_options = [
            selector.SelectOptionDict(
                value=format_device_id(d[CONF_DEVICE_ID]),
                label=f"{d.get(CONF_DEVICE_NAME, d[CONF_DEVICE_ID])} ({d.get(CONF_DEVICE_TYPE, 'relay')})",
            )
            for d in devices
        ]

        return self.async_show_form(
            step_id="remove_device",
            data_schema=vol.Schema({
                vol.Required(CONF_DEVICE_ID): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=device_options)
                )
            }),
        )
