"""Light platform for Quinetic relays and dimmers.

Relays and dimmers are exposed as individual devices with LightEntity platforms,
supporting on/off switching, dimming brightness control, state polling,
and real-time updates from RF events.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_RELAY,
    DOMAIN,
)
from .coordinator import QuineticCoordinator
from .protocol import format_device_id

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Quinetic light entities from a config entry."""
    coordinator: QuineticCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    devices_config = entry.data.get(CONF_DEVICES, [])

    entities: list[LightEntity] = []

    for dev in devices_config:
        dev_id = format_device_id(dev[CONF_DEVICE_ID])
        dev_type = dev.get(CONF_DEVICE_TYPE, DEVICE_TYPE_RELAY)
        dev_name = dev.get(CONF_DEVICE_NAME, f"Quinetic Light {dev_id[-4:]}")

        if dev_type == DEVICE_TYPE_RELAY:
            entities.append(QuineticRelayLight(coordinator, dev_id, dev_name))
        elif dev_type == DEVICE_TYPE_DIMMER:
            entities.append(QuineticDimmerLight(coordinator, dev_id, dev_name))

    async_add_entities(entities)


class QuineticBaseLight(LightEntity):
    """Base class for Quinetic light entities."""

    _attr_has_entity_name = True
    _attr_name = None  # Inherits device name
    _attr_should_poll = False  # Polling is coordinated centrally by QuineticCoordinator

    def __init__(
        self,
        coordinator: QuineticCoordinator,
        device_id: str,
        name: str,
        model_name: str,
    ) -> None:
        """Initialize the Quinetic base light entity."""
        self.coordinator = coordinator
        self._device_id = format_device_id(device_id)
        self._attr_unique_id = f"quinetic_{self._device_id}_light"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=name,
            manufacturer="Quinetic",
            model=model_name,
            via_device=(DOMAIN, f"{coordinator.entry.entry_id}_hub"),
        )

    async def async_added_to_hass(self) -> None:
        """Register callbacks when entity is added to Home Assistant."""
        self.async_on_remove(
            self.coordinator.async_add_listener(
                self.hass, self._device_id, self._handle_coordinator_update
            )
        )

    def _handle_coordinator_update(self) -> None:
        """Handle state updates from polling or incoming RF packets."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return True if device is considered available."""
        return self.coordinator.get_state(self._device_id).get("available", True)

    @property
    def is_on(self) -> bool:
        """Return True if the light is on."""
        return bool(self.coordinator.get_state(self._device_id).get("state", False))


class QuineticRelayLight(QuineticBaseLight):
    """Light entity representing a Quinetic In-Line Relay or Switch."""

    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}

    def __init__(
        self,
        coordinator: QuineticCoordinator,
        device_id: str,
        name: str,
    ) -> None:
        """Initialize Quinetic Relay Light."""
        super().__init__(
            coordinator=coordinator,
            device_id=device_id,
            name=name,
            model_name="Wireless In-Line Relay",
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the relay."""
        _LOGGER.debug("Turning on Quinetic relay '%s'", self._device_id)
        await self.coordinator.async_set_relay_state(self._device_id, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the relay."""
        _LOGGER.debug("Turning off Quinetic relay '%s'", self._device_id)
        await self.coordinator.async_set_relay_state(self._device_id, False)


class QuineticDimmerLight(QuineticBaseLight):
    """Light entity representing a Quinetic Wireless Dimmer."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def __init__(
        self,
        coordinator: QuineticCoordinator,
        device_id: str,
        name: str,
    ) -> None:
        """Initialize Quinetic Dimmer Light."""
        super().__init__(
            coordinator=coordinator,
            device_id=device_id,
            name=name,
            model_name="Wireless RF Dimmer",
        )

    @property
    def brightness(self) -> int | None:
        """Return the brightness of this light between 1..255."""
        b = self.coordinator.get_state(self._device_id).get("brightness")
        if b is not None:
            return int(b)
        return 255 if self.is_on else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the dimmer with optional brightness setting."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        _LOGGER.debug(
            "Turning on Quinetic dimmer '%s' (brightness: %s)",
            self._device_id,
            brightness,
        )
        await self.coordinator.async_set_dimmer_level(
            self._device_id, brightness=brightness, state=True
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the dimmer."""
        _LOGGER.debug("Turning off Quinetic dimmer '%s'", self._device_id)
        await self.coordinator.async_set_dimmer_level(
            self._device_id, brightness=0, state=False
        )

