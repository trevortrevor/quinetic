"""Coordinator for Quinetic RF devices.

Manages communication with the ESPHome CC1101 packet-mode proxy,
handles decoded incoming switch/device packets, manages 5-toggle pairing,
and sends transmit commands via ESPHome native API actions.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta
import logging
import time
from typing import Any

try:
    from homeassistant.components import persistent_notification as ha_pn
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import (
        async_dispatcher_connect,
        async_dispatcher_send,
    )
    from homeassistant.helpers.event import (
        async_track_state_change_event,
        async_track_time_interval,
    )
except ImportError:
    ha_pn = None  # type: ignore[assignment]
    er = None  # type: ignore[assignment]
    ConfigEntry = Any  # type: ignore[assignment, misc]
    HomeAssistant = Any  # type: ignore[assignment, misc]
    CALLBACK_TYPE = Callable[[], None]  # type: ignore[assignment, misc]

    def callback(fn: Any) -> Any:  # type: ignore[misc]
        return fn

    def async_dispatcher_connect(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return lambda: None

    def async_dispatcher_send(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        pass

    def async_track_state_change_event(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return lambda: None

    def async_track_time_interval(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return lambda: None


from .const import (
    ACTION_RELEASE,
    CMD_POLL,
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    CONF_PAIRING_TIMEOUT,
    CONF_POLL_INTERVAL,
    CONF_PROXY_SENSOR,
    CONF_PROXY_TX_SERVICE,
    CONF_SUB_TYPE,
    DEFAULT_PAIRING_TIMEOUT,
    DEFAULT_POLL_INTERVAL,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_RELAY,
    DEVICE_TYPE_SWITCH,
    DOMAIN,
    EVENT_QUINETIC_DEVICE_PAIRED,
    PAIRING_COMPANION_GRACE_SECONDS,
    PAIRING_COMPANION_MIN_TOGGLES,
    PAIRING_TOGGLE_THRESHOLD,
    SIGNAL_PAIRING_PROGRESS,
    SUB_DIMMER,
    SUB_RELAY_PLUG,
    SUB_RELAY_SWITCH,
    SYNC_WORD,
)
from .protocol import (
    QuineticPacket,
    build_dimmer_command,
    build_poll_command,
    build_relay_command,
    build_switch_command,
    decode_packet,
    decode_proxy_json,
    format_device_id,
)

_LOGGER = logging.getLogger(__name__)


def _normalize_tx_sub_type(sub_type: int | None) -> int | None:
    """Map observed RX sub_type bytes to the sub_type byte expected in TX commands."""
    if sub_type in (SUB_RELAY_PLUG, SUB_RELAY_SWITCH, SUB_DIMMER):
        return sub_type
    if sub_type == 0x01:
        return SUB_RELAY_PLUG
    return None


class QuineticCoordinator:
    """Coordinator handling ESPHome CC1101 proxy reception, TX actions, and 5-toggle pairing."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the Quinetic coordinator."""
        self.hass = hass
        self.entry = entry

        # Configuration options
        self.proxy_sensor_id: str = entry.data.get(CONF_PROXY_SENSOR, "")
        self.proxy_tx_service: str = entry.options.get(
            CONF_PROXY_TX_SERVICE, entry.data.get(CONF_PROXY_TX_SERVICE, "")
        )
        self.poll_interval: int = int(
            entry.options.get(
                CONF_POLL_INTERVAL, entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
            )
        )
        self.pairing_timeout: int = int(
            entry.options.get(
                CONF_PAIRING_TIMEOUT,
                entry.data.get(CONF_PAIRING_TIMEOUT, DEFAULT_PAIRING_TIMEOUT),
            )
        )

        # Device states: device_id -> {state: bool, brightness: int, last_seen: float, ...}
        self.device_states: dict[str, dict[str, Any]] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = defaultdict(list)

        # Polling & lifecycle
        self._unsub_poll: CALLBACK_TYPE | None = None
        self._unsub_state_listener: CALLBACK_TYPE | None = None
        self._unsub_event_bus: CALLBACK_TYPE | None = None
        self._unsub_pairing_timer: asyncio.TimerHandle | None = None
        self._last_seq: int | None = None

        # Pairing state machine (listen for 5 presses)
        self.pairing_active: bool = False
        self.pairing_end_time: float = 0.0
        self.pairing_preferred_type: str | None = None
        self._unsub_pairing_finalize_timer: asyncio.TimerHandle | None = None
        self._pairing_toggles: dict[str, list[float]] = defaultdict(list)
        self._pairing_last_toggle_time: dict[str, float] = defaultdict(float)
        self._pairing_device_types: dict[str, str] = {}
        self._pairing_device_subtypes: dict[str, int] = {}
        self._pairing_last_state: dict[str, tuple[bool | None, int | None]] = {}
        self._pairing_primary_device_id: str | None = None
        self._pairing_discovered_devices: list[dict[str, Any]] = []
        self._pairing_discovered_device: dict[str, Any] | None = None

    async def async_setup(self) -> None:
        """Set up ESPHome packet sensor listener and optional polling loop."""
        _LOGGER.debug(
            "Setting up Quinetic coordinator with proxy_sensor='%s' and tx_service='%s'",
            self.proxy_sensor_id,
            self.proxy_tx_service,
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
                "sub_type": dev.get(CONF_SUB_TYPE),
            }

        # 1. Seed sequence counter from existing proxy sensor state so startup does not replay stale presses
        if self.proxy_sensor_id:
            initial_state = self.hass.states.get(self.proxy_sensor_id)
            if initial_state is not None:
                seq, _ = decode_proxy_json(initial_state.state)
                if seq is not None:
                    self._last_seq = seq

            self._unsub_state_listener = async_track_state_change_event(
                self.hass,
                [self.proxy_sensor_id],
                self._async_handle_proxy_state_event,
            )
            _LOGGER.info("Subscribed to ESPHome Quinetic proxy sensor '%s'", self.proxy_sensor_id)

        # 2. Also listen for optional esphome.quinetic_packet bus events if enabled
        @callback
        def async_event_filter(event: Any) -> None:
            data = event.data or {}
            seq_raw = data.get("seq")
            if isinstance(seq_raw, (int, float)):
                seq = int(seq_raw)
                if seq == self._last_seq:
                    return
                self._last_seq = seq

            payload = data.get("payload") or data.get("data") or data.get("raw")
            rssi = data.get("rssi")
            if payload:
                self._async_handle_rf_frame(payload, rssi)

        self._unsub_event_bus = self.hass.bus.async_listen(
            "esphome.quinetic_packet", async_event_filter
        )

        # 3. Start periodic state polling for configured relays and dimmers
        if self.poll_interval > 0:
            has_pollable = any(
                dev.get(CONF_DEVICE_TYPE) in (DEVICE_TYPE_RELAY, DEVICE_TYPE_DIMMER)
                for dev in devices
            )
            self._unsub_poll = async_track_time_interval(
                self.hass,
                self._async_poll_devices,
                timedelta(seconds=self.poll_interval),
            )
            if has_pollable:
                self.hass.async_create_task(self._async_poll_devices(None))

    async def async_unload(self) -> None:
        """Unload coordinator and clean up listeners and timers."""
        if self._unsub_poll:
            self._unsub_poll()
            self._unsub_poll = None

        if self._unsub_state_listener:
            self._unsub_state_listener()
            self._unsub_state_listener = None

        if self._unsub_event_bus:
            self._unsub_event_bus()
            self._unsub_event_bus = None

        if self._unsub_pairing_timer:
            self._unsub_pairing_timer.cancel()
            self._unsub_pairing_timer = None

        if self._unsub_pairing_finalize_timer:
            self._unsub_pairing_finalize_timer.cancel()
            self._unsub_pairing_finalize_timer = None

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
    # RF Transmission via ESPHome Native API Actions
    # --------------------------------------------------------------------------

    def _resolve_esphome_service(self, suffix: str) -> tuple[str, str] | None:
        """Resolve the target (domain, service) for ESPHome TX calls."""
        if self.proxy_tx_service:
            service_full = self.proxy_tx_service.strip()
            if "." in service_full:
                domain, svc = service_full.split(".", 1)
                return domain, svc
            return "esphome", service_full

        esphome_services = self.hass.services.async_services().get("esphome", {})
        candidates = [name for name in esphome_services if name.endswith(suffix)]
        if not candidates:
            return None

        if self.proxy_sensor_id and er is not None and hasattr(self.hass, "config_entries"):
            ent = er.async_get(self.hass).async_get(self.proxy_sensor_id)
            config_entry_id = getattr(ent, "config_entry_id", None) if ent else None
            if config_entry_id:
                esphome_entry = self.hass.config_entries.async_get_entry(config_entry_id)
                entry_data = getattr(esphome_entry, "data", None) if esphome_entry else None
                device_name = (
                    entry_data.get("device_name") if isinstance(entry_data, dict) else None
                )
                if isinstance(device_name, str) and device_name.strip():
                    expected = f"{device_name.strip().lower().replace('-', '_')}{suffix}"
                    if expected in candidates:
                        return "esphome", expected

        if self.proxy_sensor_id:
            sensor_slug = self.proxy_sensor_id.split(".", 1)[-1]
            best_match: str | None = None
            best_score = -1
            for name in candidates:
                prefix = name[: -len(suffix)]
                if prefix and prefix in sensor_slug and len(prefix) > best_score:
                    best_match = name
                    best_score = len(prefix)
            if best_match:
                return "esphome", best_match

        return "esphome", candidates[0]

    async def async_send_rf_payload(self, payload: bytes, repeats: int = 4) -> None:
        """Transmit an RF packet through the ESPHome CC1101 packet-mode proxy."""
        target = self._resolve_esphome_service("_send_packet")
        if not target:
            _LOGGER.warning("No ESPHome '*_send_packet' service found for Quinetic transmission")
            return

        # Strip hardware sync word if present because CC1101 inserts sync1/sync0 in packet mode
        wire_payload = payload[len(SYNC_WORD):] if payload.startswith(SYNC_WORD) else payload

        domain, service = target
        try:
            await self.hass.services.async_call(
                domain,
                service,
                {
                    "payload": wire_payload.hex().upper(),
                    "repeats": repeats,
                },
                blocking=True,
            )
            _LOGGER.debug(
                "Sent Quinetic packet via '%s.%s': %s (repeats=%d)",
                domain,
                service,
                wire_payload.hex().upper(),
                repeats,
            )
        except Exception as err:
            _LOGGER.error("Failed to send RF command via '%s.%s': %s", domain, service, err)

    async def async_send_switch_action(
        self, device_id: str, action: int = 0x04, repeats: int = 4
    ) -> None:
        """Transmit a 5-byte Quinetic switch frame via ESPHome's send_switch or send_packet action."""
        clean_id = format_device_id(device_id)
        target = self._resolve_esphome_service("_send_switch")
        if target and not self.proxy_tx_service:
            domain, service = target
            try:
                await self.hass.services.async_call(
                    domain,
                    service,
                    {
                        "switch_id": clean_id,
                        "action": action & 0xFF,
                        "repeats": repeats,
                    },
                    blocking=True,
                )
                return
            except Exception as err:
                _LOGGER.debug("send_switch via '%s.%s' failed (%s), falling back to send_packet", domain, service, err)

        await self.async_send_rf_payload(build_switch_command(clean_id, action), repeats=repeats)

    async def async_set_relay_state(self, device_id: str, state: bool) -> None:
        """Turn a Quinetic relay ON or OFF and update optimistic state."""
        clean_id = format_device_id(device_id)
        raw_sub = self.device_states.get(clean_id, {}).get("sub_type")
        sub_type = _normalize_tx_sub_type(raw_sub if isinstance(raw_sub, int) else None)
        if sub_type is None:
            sub_type = SUB_RELAY_SWITCH
        packet_bytes = build_relay_command(clean_id, state, sub_type=sub_type)
        await self.async_send_rf_payload(packet_bytes)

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
        await self.async_send_rf_payload(packet_bytes, repeats=2)

    async def _async_poll_devices(self, _now: Any = None) -> None:
        """Poll all configured relays and dimmers."""
        devices = self.entry.data.get(CONF_DEVICES, [])
        for dev in devices:
            dev_type = dev.get(CONF_DEVICE_TYPE)
            if dev_type in (DEVICE_TYPE_RELAY, DEVICE_TYPE_DIMMER):
                dev_id = dev[CONF_DEVICE_ID]
                await self.async_poll_device(dev_id)
                await asyncio.sleep(0.25)

    # --------------------------------------------------------------------------
    # Inbound Packet Handling & State Updates
    # --------------------------------------------------------------------------

    @callback
    def _async_handle_proxy_state_event(self, event: Any) -> None:
        """Handle a state_changed event from the ESPHome Quinetic Last Packet sensor."""
        new_state = event.data.get("new_state") if hasattr(event, "data") else None
        if new_state is None:
            return

        seq, packet = decode_proxy_json(getattr(new_state, "state", ""))
        if seq is not None:
            if seq == self._last_seq:
                return
            self._last_seq = seq

        if packet is not None:
            self._async_handle_packet(packet)

    @callback
    def _async_handle_rf_frame(self, frame_data: bytes | str, rssi: float | None = None) -> None:
        """Handle an incoming raw RF frame (bytes or hex string)."""
        packet = decode_packet(frame_data, rssi)
        if packet:
            self._async_handle_packet(packet)

    @callback
    def _async_handle_packet(self, packet: QuineticPacket) -> None:
        """Process a decoded QuineticPacket for pairing and entity updates."""
        _LOGGER.debug("Received decoded Quinetic packet: %s", packet)

        if packet.packet_type == "poll_request":
            return

        dev_id = packet.device_id

        # Check if pairing mode is currently active
        if self.pairing_active:
            self._handle_pairing_packet(packet)

        # Update state for known devices
        if dev_id in self.device_states:
            state_dict = self.device_states[dev_id]
            state_dict["last_seen"] = time.time()
            state_dict["available"] = True
            norm_sub = _normalize_tx_sub_type(packet.sub_type)
            if norm_sub is not None:
                state_dict["sub_type"] = norm_sub

            changed = False
            if packet.state is not None and state_dict.get("state") != packet.state:
                state_dict["state"] = packet.state
                changed = True

            if packet.brightness is not None and state_dict.get("brightness") != packet.brightness:
                state_dict["brightness"] = packet.brightness
                changed = True

            if packet.packet_type == "switch":
                state_dict["last_button"] = packet.button
                state_dict["last_action"] = packet.action
                changed = True

            if changed:
                self._notify_device(dev_id)

        # Notify switch event entities and device triggers if this is a switch packet
        if packet.packet_type == "switch":
            async_dispatcher_send(
                self.hass,
                f"quinetic_switch_event_{dev_id}",
                packet.button,
                packet.action,
            )
            self.hass.bus.async_fire(
                f"{DOMAIN}_switch_event",
                {
                    "device_id": dev_id,
                    "button": packet.button,
                    "action": packet.action,
                },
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
        self._pairing_device_types.clear()
        self._pairing_device_subtypes.clear()
        self._pairing_last_state.clear()
        self._pairing_primary_device_id = None
        self._pairing_discovered_devices = []
        self._pairing_discovered_device = None

        _LOGGER.info(
            "Quinetic pairing mode activated for %d seconds. Listening for %d toggles...",
            duration,
            PAIRING_TOGGLE_THRESHOLD,
        )

        async_dispatcher_send(
            self.hass,
            SIGNAL_PAIRING_PROGRESS,
            {"active": True, "time_left": duration, "toggles": {}},
        )

        if self._unsub_pairing_timer:
            self._unsub_pairing_timer.cancel()
            self._unsub_pairing_timer = None

        if self._unsub_pairing_finalize_timer:
            self._unsub_pairing_finalize_timer.cancel()
            self._unsub_pairing_finalize_timer = None

        self._unsub_pairing_timer = self.hass.loop.call_later(
            duration, self.stop_pairing_mode
        )

    def stop_pairing_mode(self) -> None:
        """Stop pairing mode."""
        self.pairing_active = False
        if self._unsub_pairing_timer:
            self._unsub_pairing_timer.cancel()
            self._unsub_pairing_timer = None

        if self._unsub_pairing_finalize_timer:
            self._unsub_pairing_finalize_timer.cancel()
            self._unsub_pairing_finalize_timer = None

        _LOGGER.info("Quinetic pairing mode ended")
        async_dispatcher_send(
            self.hass,
            SIGNAL_PAIRING_PROGRESS,
            {"active": False, "time_left": 0, "toggles": {}},
        )

    def _handle_pairing_packet(self, packet: QuineticPacket) -> None:
        """Process an RF packet during pairing mode to count 5 toggles/presses."""
        if packet.packet_type in ("poll_request", "unknown_10b"):
            return

        # Ignore release frames so 1 physical press+release counts as 1 toggle, not 2
        if packet.packet_type == "switch" and packet.action == ACTION_RELEASE:
            return

        now = time.monotonic()
        dev_id = packet.device_id

        # Ignore unchanged background gateway poll replies during pairing
        if packet.packet_type == "poll_reply" or packet.cmd == CMD_POLL:
            cur_state = (packet.state, packet.brightness)
            prev_state = self._pairing_last_state.get(dev_id)
            self._pairing_last_state[dev_id] = cur_state
            if prev_state is None or prev_state == cur_state:
                return
        elif packet.state is not None or packet.brightness is not None:
            self._pairing_last_state[dev_id] = (packet.state, packet.brightness)

        if (
            packet.packet_type == "dimmer_state"
            or packet.brightness is not None
            or packet.sub_type == SUB_DIMMER
        ):
            self._pairing_device_types[dev_id] = DEVICE_TYPE_DIMMER
        elif packet.packet_type in ("relay_state", "poll_reply", "external_event"):
            if self._pairing_device_types.get(dev_id) != DEVICE_TYPE_DIMMER:
                self._pairing_device_types[dev_id] = DEVICE_TYPE_RELAY
        else:
            self._pairing_device_types.setdefault(dev_id, DEVICE_TYPE_SWITCH)

        norm_sub = _normalize_tx_sub_type(packet.sub_type)
        if norm_sub is not None:
            self._pairing_device_subtypes[dev_id] = norm_sub

        # Debounce burst repeats while allowing rapid human clicks
        last_time = self._pairing_last_toggle_time[dev_id]
        if (now - last_time) < 0.15:
            return

        self._pairing_last_toggle_time[dev_id] = now

        # Prune toggle timestamps older than 10s so stale presses don't linger
        recent = [ts for ts in self._pairing_toggles[dev_id] if (now - ts) <= 10.0]
        recent.append(now)
        self._pairing_toggles[dev_id] = recent
        count = len(recent)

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

        if count >= PAIRING_TOGGLE_THRESHOLD and self._pairing_primary_device_id is None:
            self._pairing_primary_device_id = dev_id
            _LOGGER.info(
                "Device '%s' reached %d toggles! Waiting %.1fs for companion relay/dimmer responses...",
                dev_id,
                PAIRING_TOGGLE_THRESHOLD,
                PAIRING_COMPANION_GRACE_SECONDS,
            )
            self._unsub_pairing_finalize_timer = self.hass.loop.call_later(
                PAIRING_COMPANION_GRACE_SECONDS, self._finalize_pairing
            )

    def _finalize_pairing(self) -> None:
        """Finalize pairing after the companion grace window and register discovered devices."""
        self._unsub_pairing_finalize_timer = None
        if not self.pairing_active or self._pairing_primary_device_id is None:
            return

        primary_id = self._pairing_primary_device_id
        primary_type = self.pairing_preferred_type or self._pairing_device_types.get(
            primary_id, DEVICE_TYPE_SWITCH
        )
        primary_entry: dict[str, Any] = {
            CONF_DEVICE_ID: primary_id,
            CONF_DEVICE_TYPE: primary_type,
            CONF_DEVICE_NAME: f"Quinetic {primary_type.capitalize()} {primary_id[-4:]}",
        }
        if (
            primary_type in (DEVICE_TYPE_RELAY, DEVICE_TYPE_DIMMER)
            and primary_id in self._pairing_device_subtypes
        ):
            primary_entry[CONF_SUB_TYPE] = self._pairing_device_subtypes[primary_id]

        discovered: list[dict[str, Any]] = [primary_entry]

        primary_times = self._pairing_toggles.get(primary_id, [])
        if primary_times:
            win_start = min(primary_times) - 0.5
            win_end = max(primary_times) + PAIRING_COMPANION_GRACE_SECONDS + 0.5

            for comp_id, comp_times in self._pairing_toggles.items():
                if comp_id == primary_id:
                    continue
                comp_type = self._pairing_device_types.get(comp_id, DEVICE_TYPE_SWITCH)
                if primary_type == DEVICE_TYPE_SWITCH and comp_type not in (
                    DEVICE_TYPE_RELAY,
                    DEVICE_TYPE_DIMMER,
                ):
                    continue
                correlated = [ts for ts in comp_times if win_start <= ts <= win_end]
                if len(correlated) >= PAIRING_COMPANION_MIN_TOGGLES:
                    comp_entry: dict[str, Any] = {
                        CONF_DEVICE_ID: comp_id,
                        CONF_DEVICE_TYPE: comp_type,
                        CONF_DEVICE_NAME: f"Quinetic {comp_type.capitalize()} {comp_id[-4:]}",
                    }
                    if (
                        comp_type in (DEVICE_TYPE_RELAY, DEVICE_TYPE_DIMMER)
                        and comp_id in self._pairing_device_subtypes
                    ):
                        comp_entry[CONF_SUB_TYPE] = self._pairing_device_subtypes[comp_id]
                    discovered.append(comp_entry)

        self._pairing_discovered_devices = discovered
        self._pairing_discovered_device = discovered[0]

        # Stop pairing mode before scheduling async_add_devices to avoid duplicate triggers
        self.stop_pairing_mode()

        for idx, dev_entry in enumerate(discovered):
            event_payload: dict[str, Any] = {
                "device_id": dev_entry[CONF_DEVICE_ID],
                "device_type": dev_entry[CONF_DEVICE_TYPE],
                "toggle_count": len(self._pairing_toggles.get(dev_entry[CONF_DEVICE_ID], [])),
            }
            if idx > 0:
                event_payload["companion_of"] = primary_id
            self.hass.bus.async_fire(EVENT_QUINETIC_DEVICE_PAIRED, event_payload)

        if ha_pn is not None:
            summary_lines = [
                f"- **{d[CONF_DEVICE_ID]}** (`{d[CONF_DEVICE_TYPE]}`)" for d in discovered
            ]
            ha_pn.async_create(
                self.hass,
                message=(
                    "Quinetic pairing discovered the following device(s):\n\n"
                    + "\n".join(summary_lines)
                    + "\n\nThey have been registered in Home Assistant."
                ),
                title="Quinetic Device Paired",
                notification_id=f"quinetic_paired_{primary_id}",
            )

        self.hass.async_create_task(
            self.async_add_devices([dict(d) for d in discovered])
        )

    async def async_add_devices(self, devices_data: list[dict[str, Any]]) -> None:
        """Add one or more paired or manually configured devices in a single reload."""
        current_devices = list(self.entry.data.get(CONF_DEVICES, []))
        existing_ids = {format_device_id(dev[CONF_DEVICE_ID]) for dev in current_devices}
        added_any = False

        for device_data in devices_data:
            dev_id = format_device_id(device_data[CONF_DEVICE_ID])
            if dev_id in existing_ids:
                _LOGGER.info("Device '%s' is already registered in Quinetic integration", dev_id)
                continue

            dev_type = device_data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_RELAY)
            dev_name = device_data.get(
                CONF_DEVICE_NAME, f"Quinetic {dev_type.capitalize()} {dev_id[-4:]}"
            )
            new_device_entry: dict[str, Any] = {
                CONF_DEVICE_ID: dev_id,
                CONF_DEVICE_TYPE: dev_type,
                CONF_DEVICE_NAME: dev_name,
            }
            if CONF_SUB_TYPE in device_data and device_data[CONF_SUB_TYPE] is not None:
                new_device_entry[CONF_SUB_TYPE] = device_data[CONF_SUB_TYPE]

            current_devices.append(new_device_entry)
            existing_ids.add(dev_id)
            added_any = True

        if not added_any:
            return

        new_data = dict(self.entry.data)
        new_data[CONF_DEVICES] = current_devices
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        await self.hass.config_entries.async_reload(self.entry.entry_id)

    async def async_add_device(self, device_data: dict[str, Any]) -> None:
        """Add a newly paired or manually configured device to the integration."""
        await self.async_add_devices([device_data])
