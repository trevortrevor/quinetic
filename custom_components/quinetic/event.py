"""Event platform for Quinetic kinetic wall switches.

Exposes physical switch buttons as EventEntity instances, detecting
presses and releases according to Home Assistant event standards.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.event import (
    EventDeviceClass,
    EventEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    ACTION_PRESS,
    ACTION_RELEASE,
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    DEVICE_TYPE_SWITCH,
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
    """Set up Quinetic event entities for kinetic wall switches."""
    coordinator: QuineticCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    devices_config = entry.data.get(CONF_DEVICES, [])

    entities: list[EventEntity] = []

    for dev in devices_config:
        dev_id = format_device_id(dev[CONF_DEVICE_ID])
        dev_type = dev.get(CONF_DEVICE_TYPE, DEVICE_TYPE_SWITCH)
        dev_name = dev.get(CONF_DEVICE_NAME, f"Quinetic Switch {dev_id[-4:]}")

        if dev_type == DEVICE_TYPE_SWITCH:
            # Create an event entity for the switch
            entities.append(QuineticSwitchEvent(coordinator, dev_id, dev_name))

    async_add_entities(entities)


class QuineticSwitchEvent(EventEntity):
    """Event entity representing a Quinetic Kinetic Wall Switch."""

    _attr_has_entity_name = True
    _attr_name = None  # Inherit device name
    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = [ACTION_PRESS, ACTION_RELEASE]

    def __init__(
        self,
        coordinator: QuineticCoordinator,
        device_id: str,
        name: str,
    ) -> None:
        """Initialize Quinetic switch event entity."""
        self.coordinator = coordinator
        self._device_id = format_device_id(device_id)
        self._attr_unique_id = f"quinetic_{self._device_id}_event"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=name,
            manufacturer="Quinetic",
            model="Kinetic Wireless Switch",
            via_device=(DOMAIN, f"{coordinator.entry.entry_id}_hub"),
        )

    async def async_added_to_hass(self) -> None:
        """Register dispatcher signal when entity is added to Home Assistant."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"quinetic_switch_event_{self._device_id}",
                self._handle_switch_event,
            )
        )

    @callback
    def _handle_switch_event(self, button: int, action: str) -> None:
        """Handle incoming switch press/release event."""
        _LOGGER.debug(
            "Quinetic switch '%s' received action '%s' on button %d",
            self._device_id,
            action,
            button,
        )
        if action in self._attr_event_types:
            self._trigger_event(action, {"button": button})
            self.async_write_ha_state()

