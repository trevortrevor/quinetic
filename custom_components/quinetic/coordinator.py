"""Coordinator for Quinetic RF devices.

Manages communication with the RF proxy (transmitter/receiver),
polls relays and dimmers periodically, listens for RF events,
and manages the 5-toggle device pairing workflow.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time
from typing import Any

try:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.dispatcher import (
        async_dispatcher_connect,
        async_dispatcher_send,
    )
    from homeassistant.helpers.event import async_track_time_interval
except ImportError:
    ConfigEntry = Any  # type: ignore[assignment, misc]
    HomeAssistant = Any  # type: ignore[assignment, misc]
    CALLBACK_TYPE = Callable[[], None]  # type: ignore[assignment, misc]
    HomeAssistantError = Exception  # type: ignore[assignment, misc]

    def callback(fn: Any) -> Any:  # type: ignore[misc]
        return fn

    def async_dispatcher_connect(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return lambda: None

    def async_dispatcher_send(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        pass

    def async_track_time_interval(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return lambda: None


from .const import (
    ACTION_PRESS,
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
    DEVICE_TYPE_RELAY,
    DEVICE_TYPE_SWITCH,
    DOMAIN,
    EVENT_QUINETIC_DEVICE_PAIRED,
    PAIRING_TOGGLE_THRESHOLD,
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_PAIRING_PROGRESS,
)
from .protocol import (
    QuineticPacket,
    QuineticRFCommand,
    build_dimmer_command,
    build_poll_command,
    build_relay_command,
    decode_packet,
    format_device_id,
)

_LOGGER = logging.getLogger(__name__)

# Try to import radio_frequency helper functions if available in Home Assistant
try:
    from homeassistant.components.radio_frequency import (
        async_send_command as rf_async_send_command,
        async_subscribe_receiver as rf_async_subscribe_receiver,
    )
    HAVE_RF_HELPERS = True
except (ImportError, AttributeError):
    HAVE_RF_HELPERS = False
    rf_async_send_command = None  # type: ignore[assignment]
    rf_async_subscribe_receiver = None  # type: ignore[assignment]


class QuineticCoordinator:
    """Coordinator handling RF transmission, receiving, polling, and 5-toggle pairing."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the Quinetic coordinator."""
        self.hass = hass
        self.entry = entry

        # Configuration options
        self.transmitter_id: str = entry.data.get(CONF_TRANSMITTER, "")
        self.receiver_id: str = entry.data.get(CONF_RECEIVER, "")
        self.frequency: int = entry.options.get(
            CONF_FREQUENCY, entry.data.get(CONF_FREQUENCY, DEFAULT_FREQUENCY)
        )
        self.poll_interval: int = entry.options.get(
            CONF_POLL_INTERVAL, entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        self.pairing_timeout: int = entry.options.get(
            CONF_PAIRING_TIMEOUT, entry.data.get(CONF_PAIRING_TIMEOUT, DEFAULT_PAIRING_TIMEOUT)
        )

        # Device states: device_id -> {state: bool, brightness: int, last_seen: float, ...}
        self.device_states: dict[str, dict[str, Any]] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = defaultdict(list)

        # Polling & lifecycle
        self._unsub_poll: CALLBACK_TYPE | None = None
        self._unsub_receiver: CALLBACK_TYPE | None = None
        self._unsub_event_bus: CALLBACK_TYPE | None = None
        self._unsub_pairing_timer: CALLBACK_TYPE | None = None

        # Pairing state machine (listen for 5 toggles)
        self.pairing_active: bool = False
        self.pairing_end_time: float = 0.0
        self.pairing_preferred_type: str | None = None
        self._pairing_toggles: dict[str, list[float]] = defaultdict(list)
        self._pairing_last_toggle_time: dict[str, float] = defaultdict(float)
        self._pairing_discovered_device: dict[str, Any] | None = None

    async def async_setup(self) -> None:
        """Set up RF listeners and start the periodic polling loop."""
        _LOGGER.debug(
            "Setting up Quinetic coordinator with transmitter '%s' and receiver '%s'",
            self.transmitter_id,
            self.receiver_id,
        )

        # Initialize states for known devices from config entry
        devices = self.entry.data.get(CONF_DEVICES, [])
        for dev in devices:
            dev_id = format_device_id(dev[CONF_DEVICE_ID])
            dev_type = dev.get(CONF_DEVICE_TYPE, DEVICE_TYPE_RELAY)
            self.device_states[dev_id] = {
                "state": False,
                "brightness": 255 if dev_type == DEVICE_TYPE_DIMMER else None,
                "available": True,
                "last_seen": 0.0,
            }

        # 1. Subscribe to RF Receiver using radio_frequency building block if available
        if HAVE_RF_HELPERS and self.receiver_id and rf_async_subscribe_receiver:
            try:
                self._unsub_receiver = rf_async_subscribe_receiver(
                    self.hass,
                    self.receiver_id,
                    self._async_handle_rf_frame,
                )
                _LOGGER.info("Subscribed to RF receiver '%s'", self.receiver_id)
            except Exception as err:
                _LOGGER.warning(
                    "Could not subscribe to receiver '%s' via RF helper (%s); falling back to event bus",
                    self.receiver_id,
                    err,
                )

        # 2. Also listen for events from Home Assistant event bus (ESPHome RF proxy / generic RF bridges)
        @callback
        def async_event_filter(event: Any) -> None:
            data = event.data
            payload = data.get("payload") or data.get("data") or data.get("raw")
            rssi = data.get("rssi")
            if payload:
                self._async_handle_rf_frame(payload, rssi)

        self._unsub_event_bus = self.hass.bus.async_listen(
            "radio_frequency_received", async_event_filter
        )

        # 3. Start periodic state polling for relays and dimmers
        if self.poll_interval > 0:
            self._unsub_poll = async_track_time_interval(
                self.hass,
                self._async_poll_devices,
                timedelta(seconds=self.poll_interval),
            )
            # Run an initial poll shortly after startup
            self.hass.async_create_task(self._async_poll_devices(None))

    async def async_unload(self) -> None:
        """Unload coordinator and clean up listeners and timers."""
        if self._unsub_poll:
            self._unsub_poll()
            self._unsub_poll = None

        if self._unsub_receiver:
            self._unsub_receiver()
            self._unsub_receiver = None

        if self._unsub_event_bus:
            self._unsub_event_bus()
            self._unsub_event_bus = None

        if self._unsub_pairing_timer:
            self._unsub_pairing_timer()
            self._unsub_pairing_timer = None

        self.pairing_active = False

    def async_add_listener(
        self, hass: Any, device_id: str, callback_fn: Callable[[], None]
    ) -> CALLBACK_TYPE:
        """Register a callback for updates to a specific device."""
        self._listeners[device_id].append(callback_fn)

        @callback
        def remove_listener() -> None:
            if callback_fn in self._listeners[device_id]:
                self._listeners[device_id].remove(callback_fn)

        return remove_listener

    def get_state(self, device_id: str) -> dict[str, Any]:
        """Return the current state dictionary for a device."""
        clean_id = format_device_id(device_id)
        return self.device_states.get(
            clean_id,
            {"state": False, "brightness": None, "available": True, "last_seen": 0.0},
        )

    # --------------------------------------------------------------------------
    # RF Transmission (Relays, Dimmers, Polling)
    # --------------------------------------------------------------------------

    async def async_send_rf_payload(self, payload: bytes) -> None:
        """Transmit an RF packet using the selected radio_frequency transmitter."""
        if not self.transmitter_id:
            _LOGGER.warning("No RF transmitter configured for Quinetic integration")
            return

        cmd = QuineticRFCommand(
            payload=payload,
            frequency=self.frequency,
            repeat_count=4,
        )

        # Try native radio_frequency building block helper first
        if HAVE_RF_HELPERS and rf_async_send_command:
            try:
                await rf_async_send_command(self.hass, self.transmitter_id, cmd)
                _LOGGER.debug(
                    "Sent Quinetic RF command to '%s' (%d Hz): %s",
                    self.transmitter_id,
                    self.frequency,
                    payload.hex(),
                )
                return
            except Exception as err:
                _LOGGER.debug("rf_async_send_command failed (%s), trying service call", err)

        # Fallback to standard Home Assistant service call
        try:
            domain, service = "radio_frequency", "send_command"
            service_data = {
                "entity_id": self.transmitter_id,
                "command": cmd.to_dict(),
            }
            await self.hass.services.async_call(
                domain, service, service_data, blocking=True
            )
            _LOGGER.debug("Sent Quinetic RF payload via service to %s", self.transmitter_id)
        except Exception as err:
            # If radio_frequency.send_command service is not yet registered, try esphome service fallback
            _LOGGER.error("Failed to send RF command via transmitter '%s': %s", self.transmitter_id, err)

    async def async_set_relay_state(self, device_id: str, state: bool) -> None:
        """Turn a Quinetic relay ON or OFF and update optimistic state."""
        clean_id = format_device_id(device_id)
        packet_bytes = build_relay_command(clean_id, state)
        await self.async_send_rf_payload(packet_bytes)

        # Optimistic state update
        if clean_id in self.device_states:
            self.device_states[clean_id]["state"] = state
            self.device_states[clean_id]["last_seen"] = time.time()
            self._notify_device(clean_id)

    async def async_set_dimmer_level(
        self, device_id: str, brightness: int | None, state: bool = True
    ) -> None:
        """Set brightness or power state for a Quinetic dimmer."""
        clean_id = format_device_id(device_id)
        packet_bytes = build_dimmer_command(clean_id, brightness, state)
        await self.async_send_rf_payload(packet_bytes)

        # Optimistic state update
        if clean_id in self.device_states:
            self.device_states[clean_id]["state"] = state
            if brightness is not None:
                self.device_states[clean_id]["brightness"] = brightness
            self.device_states[clean_id]["last_seen"] = time.time()
            self._notify_device(clean_id)

    async def async_poll_device(self, device_id: str) -> None:
        """Send a poll packet to query the state of an individual relay or dimmer."""
        clean_id = format_device_id(device_id)
        packet_bytes = build_poll_command(clean_id)
        _LOGGER.debug("Polling Quinetic device '%s'", clean_id)
        await self.async_send_rf_payload(packet_bytes)

    async def _async_poll_devices(self, _now: Any = None) -> None:
        """Poll all configured relays and dimmers."""
        devices = self.entry.data.get(CONF_DEVICES, [])
        for dev in devices:
            dev_type = dev.get(CONF_DEVICE_TYPE)
            if dev_type in (DEVICE_TYPE_RELAY, DEVICE_TYPE_DIMMER):
                dev_id = dev[CONF_DEVICE_ID]
                await self.async_poll_device(dev_id)
                # Small pause to avoid RF packet crowding
                await asyncio.sleep(0.25)

    # --------------------------------------------------------------------------
    # Inbound RF Handling & State Updates
    # --------------------------------------------------------------------------

    @callback
    def _async_handle_rf_frame(self, frame_data: bytes | str, rssi: float | None = None) -> None:
        """Handle an incoming RF frame from the receiver or event bus."""
        packet = decode_packet(frame_data, rssi)
        if not packet:
            return

        _LOGGER.debug("Received decoded Quinetic packet: %s", packet)

        dev_id = packet.device_id

        # Check if pairing mode is currently active
        if self.pairing_active:
            self._handle_pairing_packet(packet)

        # Update state for known devices
        if dev_id in self.device_states:
            state_dict = self.device_states[dev_id]
            state_dict["last_seen"] = time.time()
            state_dict["available"] = True

            changed = False
            if packet.state is not None and state_dict.get("state") != packet.state:
                state_dict["state"] = packet.state
                changed = True

            if packet.brightness is not None and state_dict.get("brightness") != packet.brightness:
                state_dict["brightness"] = packet.brightness
                changed = True

            if packet.packet_type == "switch":
                # Kinetic wall switch press/release
                state_dict["last_button"] = packet.button
                state_dict["last_action"] = packet.action
                changed = True

            if changed:
                self._notify_device(dev_id)

        # Notify switch event entities if this is a switch packet
        if packet.packet_type == "switch":
            async_dispatcher_send(
                self.hass,
                f"quinetic_switch_event_{dev_id}",
                packet.button,
                packet.action,
            )

    def _notify_device(self, device_id: str) -> None:
        """Notify all registered entity listeners for this device."""
        for listener in list(self._listeners.get(device_id, [])):
            try:
                listener()
            except Exception as err:
                _LOGGER.exception("Error notifying listener for device %s: %s", device_id, err)

    # --------------------------------------------------------------------------
    # 5-Toggle Pairing Workflow
    # --------------------------------------------------------------------------

    def start_pairing_mode(
        self, timeout: int | None = None, preferred_type: str | None = None
    ) -> None:
        """Enter pairing mode and start listening for 5 toggles from a device."""
        duration = timeout or self.pairing_timeout
        self.pairing_active = True
        self.pairing_end_time = time.monotonic() + duration
        self.pairing_preferred_type = preferred_type
        self._pairing_toggles.clear()
        self._pairing_last_toggle_time.clear()
        self._pairing_discovered_device = None

        _LOGGER.info(
            "Quinetic pairing mode activated for %d seconds. Listening for %d toggles...",
            duration,
            PAIRING_TOGGLE_THRESHOLD,
        )

        # Broadcast progress
        async_dispatcher_send(
            self.hass,
            SIGNAL_PAIRING_PROGRESS,
            {"active": True, "time_left": duration, "toggles": {}},
        )

        # Schedule automatic stop after timeout
        if self._unsub_pairing_timer:
            self._unsub_pairing_timer()

        self._unsub_pairing_timer = self.hass.loop.call_later(
            duration, self.stop_pairing_mode
        )

    def stop_pairing_mode(self) -> None:
        """Stop pairing mode."""
        self.pairing_active = False
        if self._unsub_pairing_timer:
            self._unsub_pairing_timer()
            self._unsub_pairing_timer = None

        _LOGGER.info("Quinetic pairing mode ended")
        async_dispatcher_send(
            self.hass,
            SIGNAL_PAIRING_PROGRESS,
            {"active": False, "time_left": 0, "toggles": {}},
        )

    def _handle_pairing_packet(self, packet: QuineticPacket) -> None:
        """Process an RF packet during pairing mode to count toggles."""
        now = time.monotonic()
        dev_id = packet.device_id

        # Debounce multiple RF packet repeats from the same physical action (300ms window)
        last_time = self._pairing_last_toggle_time[dev_id]
        if (now - last_time) < 0.35:
            return

        self._pairing_last_toggle_time[dev_id] = now
        self._pairing_toggles[dev_id].append(now)
        count = len(self._pairing_toggles[dev_id])

        _LOGGER.info(
            "Pairing mode detected toggle %d/%d for device '%s' (type: %s)",
            count,
            PAIRING_TOGGLE_THRESHOLD,
            dev_id,
            packet.packet_type,
        )

        async_dispatcher_send(
            self.hass,
            SIGNAL_PAIRING_PROGRESS,
            {
                "active": True,
                "time_left": max(0, int(self.pairing_end_time - now)),
                "device_id": dev_id,
                "toggle_count": count,
                "threshold": PAIRING_TOGGLE_THRESHOLD,
            },
        )

        # Check if we have reached the 5-toggle threshold
        if count >= PAIRING_TOGGLE_THRESHOLD:
            _LOGGER.info(
                "Device '%s' reached %d toggles! Successfully paired.",
                dev_id,
                PAIRING_TOGGLE_THRESHOLD,
            )
            # Determine device type
            if self.pairing_preferred_type:
                dev_type = self.pairing_preferred_type
            elif packet.packet_type == "dimmer_state" or packet.brightness is not None:
                dev_type = DEVICE_TYPE_DIMMER
            elif packet.packet_type in ("relay_state", "poll_reply", "external_event"):
                dev_type = DEVICE_TYPE_RELAY
            else:
                dev_type = DEVICE_TYPE_SWITCH

            self._pairing_discovered_device = {
                CONF_DEVICE_ID: dev_id,
                CONF_DEVICE_TYPE: dev_type,
                CONF_DEVICE_NAME: f"Quinetic {dev_type.capitalize()} {dev_id[-4:]}",
            }

            # Fire Home Assistant bus event
            self.hass.bus.async_fire(
                EVENT_QUINETIC_DEVICE_PAIRED,
                {
                    "device_id": dev_id,
                    "device_type": dev_type,
                    "toggle_count": count,
                },
            )

            # Create persistent notification
            self.hass.components.persistent_notification.async_create(
                message=(
                    f"Quinetic device **{dev_id}** was successfully paired after 5 toggles!\n\n"
                    f"Device Type: `{dev_type}`\n"
                    "It has been registered in Home Assistant."
                ),
                title="Quinetic Device Paired",
                notification_id=f"quinetic_paired_{dev_id}",
            )

            # Add device to config entry
            self.hass.async_create_task(self.async_add_device(self._pairing_discovered_device))

            # Stop pairing mode
            self.stop_pairing_mode()

    async def async_add_device(self, device_data: dict[str, Any]) -> None:
        """Add a newly paired or manually configured device to the integration."""
        dev_id = format_device_id(device_data[CONF_DEVICE_ID])
        dev_type = device_data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_RELAY)
        dev_name = device_data.get(CONF_DEVICE_NAME, f"Quinetic {dev_id}")

        current_devices = list(self.entry.data.get(CONF_DEVICES, []))

        # Check if already present
        for dev in current_devices:
            if format_device_id(dev[CONF_DEVICE_ID]) == dev_id:
                _LOGGER.info("Device '%s' is already registered in Quinetic integration", dev_id)
                return

        new_device_entry = {
            CONF_DEVICE_ID: dev_id,
            CONF_DEVICE_TYPE: dev_type,
            CONF_DEVICE_NAME: dev_name,
        }
        current_devices.append(new_device_entry)

        # Update entry data and reload entry to instantiate entities
        new_data = dict(self.entry.data)
        new_data[CONF_DEVICES] = current_devices
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        await self.hass.config_entries.async_reload(self.entry.entry_id)
