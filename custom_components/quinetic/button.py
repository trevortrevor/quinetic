"""Button platform for Quinetic RF Hub management.

Provides frontend buttons to initiate 5-toggle pairing mode and force state polling.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import QuineticCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Quinetic hub buttons from a config entry."""
    coordinator: QuineticCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    async_add_entities([
        QuineticPairingButton(coordinator),
        QuineticPollAllButton(coordinator),
    ])


class QuineticHubBaseButton(ButtonEntity):
    """Base class for Quinetic Hub buttons."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: QuineticCoordinator) -> None:
        """Initialize base hub button."""
        self.coordinator = coordinator
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.entry.entry_id}_hub")},
            name="Quinetic RF Hub",
            manufacturer="Quinetic",
            model="RF Proxy Hub",
        )


class QuineticPairingButton(QuineticHubBaseButton):
    """Button to start the 5-toggle pairing mode."""

    _attr_name = "Start 5-Toggle Pairing Mode"
    _attr_icon = "mdi:radio-hand-held"

    def __init__(self, coordinator: QuineticCoordinator) -> None:
        """Initialize pairing button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"quinetic_{coordinator.entry.entry_id}_pairing_button"

    async def async_press(self) -> None:
        """Handle button press to enter pairing mode."""
        _LOGGER.info("User requested 5-toggle pairing mode from UI button")
        self.coordinator.start_pairing_mode()


class QuineticPollAllButton(QuineticHubBaseButton):
    """Button to poll all configured relays and dimmers immediately."""

    _attr_name = "Poll All Devices"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: QuineticCoordinator) -> None:
        """Initialize poll-all button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"quinetic_{coordinator.entry.entry_id}_poll_all_button"

    async def async_press(self) -> None:
        """Handle button press to poll all relays and dimmers."""
        _LOGGER.info("User requested immediate poll of all Quinetic devices")
        await self.coordinator._async_poll_devices(None)

