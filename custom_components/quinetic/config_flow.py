"""Config flow and options flow for Quinetic RF integration."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    CONF_FREQUENCY,
    CONF_PAIRING_TIMEOUT,
    CONF_POLL_INTERVAL,
    CONF_RECEIVER,
    CONF_TRANSMITTER,
    DEFAULT_FREQUENCY,
    DEFAULT_PAIRING_TIMEOUT,
    DEFAULT_POLL_INTERVAL,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_NAMES,
    DEVICE_TYPE_RELAY,
    DEVICE_TYPE_SWITCH,
    DEVICE_TYPES,
    DOMAIN,
    PAIRING_TOGGLE_THRESHOLD,
    SIGNAL_PAIRING_PROGRESS,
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
        self._pairing_device_id: str | None = None
        self._pairing_device_type: str = DEVICE_TYPE_RELAY
        self._pairing_toggles_detected: int = 0
        self._unsub_progress: Any = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: Configure the RF Proxy hardware (transmitter & receiver)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._hub_data = {
                CONF_TRANSMITTER: user_input.get(CONF_TRANSMITTER, ""),
                CONF_RECEIVER: user_input.get(CONF_RECEIVER, ""),
                CONF_FREQUENCY: user_input.get(CONF_FREQUENCY, DEFAULT_FREQUENCY),
                CONF_POLL_INTERVAL: user_input.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
                CONF_PAIRING_TIMEOUT: user_input.get(CONF_PAIRING_TIMEOUT, DEFAULT_PAIRING_TIMEOUT),
            }
            # Proceed to device menu
            return await self.async_step_device_menu()

        # Build schema using selectors when available
        data_schema = vol.Schema(
            {
                vol.Required(CONF_TRANSMITTER): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="radio_frequency")
                ),
                vol.Required(CONF_RECEIVER): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="radio_frequency")
                ),
                vol.Optional(
                    CONF_FREQUENCY, default=DEFAULT_FREQUENCY
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=300000000,
                        max=928000000,
                        step=1000,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="Hz",
                    )
                ),
                vol.Optional(
                    CONF_POLL_INTERVAL, default=DEFAULT_POLL_INTERVAL
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=5,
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
            description_placeholders={
                "default_freq": f"{DEFAULT_FREQUENCY / 1_000_000:.2f} MHz"
            },
        )

    async def async_step_device_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu allowing user to pair via 5 toggles, add manually, or finish."""
        return self.async_show_menu(
            step_id="device_menu",
            menu_options=["pair", "manual_add", "finish"],
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step: Enter pairing mode and listen for 5 toggles."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # User submitted pairing parameters or clicked continue after toggles
            device_type = user_input.get(CONF_DEVICE_TYPE, DEVICE_TYPE_RELAY)
            # If user entered a known device ID or it was detected
            detected_id = user_input.get(CONF_DEVICE_ID) or self._pairing_device_id

            if not detected_id:
                errors["base"] = "no_device_detected"
            else:
                clean_id = format_device_id(detected_id)
                dev_name = user_input.get(
                    CONF_DEVICE_NAME, f"Quinetic {device_type.capitalize()} {clean_id[-4:]}"
                )
                self._devices.append({
                    CONF_DEVICE_ID: clean_id,
                    CONF_DEVICE_TYPE: device_type,
                    CONF_DEVICE_NAME: dev_name,
                })
                # Offer to add more or finish
                return await self.async_step_device_menu()

        # Schema with device type preference and optional manual ID override
        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_DEVICE_TYPE, default=DEVICE_TYPE_RELAY
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=k, label=v)
                            for k, v in DEVICE_TYPE_NAMES.items()
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_DEVICE_NAME, default="Quinetic Device"
                ): selector.TextSelector(),
                vol.Optional(
                    CONF_DEVICE_ID
                ): selector.TextSelector(),
            }
        )

        return self.async_show_form(
            step_id="pair",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "toggles_needed": str(PAIRING_TOGGLE_THRESHOLD),
            },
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
            title=f"Quinetic RF ({self._hub_data.get(CONF_TRANSMITTER, 'Hub')})",
            data=final_data,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return QuineticOptionsFlowHandler(config_entry)


class QuineticOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for Quinetic RF."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self.config_entry = config_entry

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
        """Configure general settings (polling interval, frequency)."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_freq = self.config_entry.options.get(
            CONF_FREQUENCY,
            self.config_entry.data.get(CONF_FREQUENCY, DEFAULT_FREQUENCY),
        )
        current_poll = self.config_entry.options.get(
            CONF_POLL_INTERVAL,
            self.config_entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
        )

        data_schema = vol.Schema(
            {
                vol.Required(CONF_FREQUENCY, default=current_freq): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=300000000,
                        max=928000000,
                        step=1000,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="Hz",
                    )
                ),
                vol.Required(CONF_POLL_INTERVAL, default=current_poll): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=5,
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

        return self.async_create_entry(
            title="",
            data=dict(self.config_entry.options),
        )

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

