"""The Quinetic RF integration for Home Assistant.

Enables control and monitoring of Quinetic RF relays, dimmers, and kinetic switches
using Home Assistant's Radio Frequency building block integration and RF proxies
such as an ESP32 with CC1101 module running ESPHome.
"""

from __future__ import annotations

import logging
from typing import Any

try:
    import voluptuous as vol
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.helpers import config_validation as cv
except ImportError:
    # Fallbacks for offline execution/testing outside Home Assistant
    vol = None  # type: ignore[assignment]
    cv = None  # type: ignore[assignment]
    ConfigEntry = Any  # type: ignore[assignment, misc]
    HomeAssistant = Any  # type: ignore[assignment, misc]
    ServiceCall = Any  # type: ignore[assignment, misc]


from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_TYPE,
    CONF_PAIRING_TIMEOUT,
    DEVICE_TYPES,
    DOMAIN,
    PLATFORMS,
    SERVICE_PAIR_DEVICE,
    SERVICE_POLL_DEVICE,
    SERVICE_START_PAIRING,
    SERVICE_STOP_PAIRING,
)
from .coordinator import QuineticCoordinator
from .protocol import format_device_id

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the Quinetic RF component and services."""
    hass.data.setdefault(DOMAIN, {})

    async def handle_start_pairing(call: ServiceCall) -> None:
        """Handle start pairing service call."""
        timeout = call.data.get(CONF_PAIRING_TIMEOUT)
        device_type = call.data.get(CONF_DEVICE_TYPE)
        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
            coord: QuineticCoordinator = entry_data.get("coordinator")
            if coord:
                coord.start_pairing_mode(timeout=timeout, preferred_type=device_type)

    async def handle_stop_pairing(call: ServiceCall) -> None:
        """Handle stop pairing service call."""
        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
            coord: QuineticCoordinator = entry_data.get("coordinator")
            if coord:
                coord.stop_pairing_mode()

    async def handle_poll_device(call: ServiceCall) -> None:
        """Handle poll device service call."""
        device_id = call.data.get(CONF_DEVICE_ID)
        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
            coord: QuineticCoordinator = entry_data.get("coordinator")
            if coord:
                if device_id:
                    await coord.async_poll_device(device_id)
                else:
                    await coord._async_poll_devices(None)

    async def handle_pair_device(call: ServiceCall) -> None:
        """Directly add and pair a device."""
        device_id = format_device_id(call.data[CONF_DEVICE_ID])
        device_type = call.data[CONF_DEVICE_TYPE]
        name = call.data.get("name", f"Quinetic {device_type.capitalize()} {device_id[-4:]}")

        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
            coord: QuineticCoordinator = entry_data.get("coordinator")
            if coord:
                await coord.async_add_device({
                    CONF_DEVICE_ID: device_id,
                    CONF_DEVICE_TYPE: device_type,
                    "name": name,
                })

    # Register services
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_PAIRING,
        handle_start_pairing,
        schema=vol.Schema({
            vol.Optional(CONF_PAIRING_TIMEOUT): cv.positive_int,
            vol.Optional(CONF_DEVICE_TYPE): vol.In(DEVICE_TYPES),
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_PAIRING,
        handle_stop_pairing,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_POLL_DEVICE,
        handle_poll_device,
        schema=vol.Schema({
            vol.Optional(CONF_DEVICE_ID): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_PAIR_DEVICE,
        handle_pair_device,
        schema=vol.Schema({
            vol.Required(CONF_DEVICE_ID): cv.string,
            vol.Required(CONF_DEVICE_TYPE): vol.In(DEVICE_TYPES),
            vol.Optional("name"): cv.string,
        }),
    )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Quinetic RF from a config entry."""
    _LOGGER.debug("Setting up Quinetic RF entry: %s", entry.entry_id)

    coordinator = QuineticCoordinator(hass, entry)
    await coordinator.async_setup()

    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
    }

    # Forward setup to all platforms: light, event, button
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Listen for options changes
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Quinetic RF config entry."""
    _LOGGER.debug("Unloading Quinetic RF entry: %s", entry.entry_id)

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coordinator: QuineticCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        await coordinator.async_unload()
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload Quinetic RF config entry."""
    await hass.config_entries.async_reload(entry.entry_id)
