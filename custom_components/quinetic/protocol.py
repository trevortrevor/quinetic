"""Low-level Quinetic RF protocol encoder and decoder.

Implements CC1101 packet framing, CRC16 AUG-CCITT checksum calculation,
command generation for relays/dimmers, poll requests, and switch
press/release decoding.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .const import (
    ACTION_PRESS,
    ACTION_RELEASE,
    ACTION_TOGGLE,
    CMD_CONTROL,
    CMD_EXTERNAL_EVENT,
    CMD_POLL,
    CMD_STATE_REPLY,
    CRC16_AUG_CCITT_INIT,
    CRC16_AUG_CCITT_POLY,
    DEFAULT_FREQUENCY,
    POLL_MAGIC,
    SUB_DIMMER,
    SUB_RELAY_PLUG,
    SUB_RELAY_SWITCH,
    SYNC_WORD,
)

_LOGGER = logging.getLogger(__name__)

# Try to import RadioFrequencyCommand from HA or rf_protocols if present
try:
    from homeassistant.components.radio_frequency import RadioFrequencyCommand
    from homeassistant.components.radio_frequency.const import ModulationType
    HAVE_HA_RF = True
except (ImportError, AttributeError):
    try:
        from rf_protocols import RadioFrequencyCommand, ModulationType
        HAVE_HA_RF = True
    except (ImportError, AttributeError):
        HAVE_HA_RF = False
        RadioFrequencyCommand = object  # type: ignore[misc, assignment]
        ModulationType = None  # type: ignore[misc, assignment]


def crc16_aug_ccitt(data: bytes, init: int = CRC16_AUG_CCITT_INIT) -> int:
    """Calculate CRC-16 AUG-CCITT over the provided byte sequence.

    Polynomial: 0x1021 (x^16 + x^12 + x^5 + 1)
    Initial Value: 0x1D0F
    Reflect In/Out: False
    Xor Out: 0x0000
    """
    crc = init
    for byte in data:
        crc ^= (byte << 8)
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ CRC16_AUG_CCITT_POLY) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def format_device_id(device_id: str | int | bytes) -> str:
    """Format any representation of a device ID into standard uppercase hex string."""
    if isinstance(device_id, bytes):
        return device_id.hex().upper()
    if isinstance(device_id, int):
        return f"{device_id:04X}"
    # Clean up string
    clean = device_id.strip().replace(":", "").replace("-", "").replace("0x", "").upper()
    if len(clean) % 2 != 0:
        clean = "0" + clean
    return clean


def parse_device_id(device_id_str: str) -> bytes:
    """Convert a formatted device ID hex string into bytes."""
    clean = format_device_id(device_id_str)
    return bytes.fromhex(clean)


@dataclass
class QuineticPacket:
    """Decoded Quinetic RF packet."""

    device_id: str
    packet_type: str  # "switch", "relay_state", "dimmer_state", "poll_reply", "external_event"
    raw_bytes: bytes
    state: bool | None = None
    brightness: int | None = None  # 1..255 (scaled for Home Assistant)
    brightness_pct: int | None = None  # 1..100
    button: int = 1
    action: str | None = None  # "press", "release", "toggle"
    rssi: float | None = None

    @property
    def is_toggle(self) -> bool:
        """Return True if this packet represents a user toggle action."""
        if self.action in (ACTION_PRESS, ACTION_TOGGLE):
            return True
        if self.state is not None:
            return True
        return False


class QuineticRFCommand(RadioFrequencyCommand):  # type: ignore[misc]
    """Home Assistant Radio Frequency Building Block command for Quinetic devices."""

    def __init__(
        self,
        payload: bytes,
        frequency: int = DEFAULT_FREQUENCY,
        repeat_count: int = 4,
        modulation: str = "2-FSK",
    ) -> None:
        """Initialize Quinetic RF Command."""
        self.frequency = frequency
        self.payload = payload
        self.repeat_count = repeat_count
        self.modulation = modulation
        self._raw_timings: list[int] | None = None

    def get_raw_payload(self) -> bytes:
        """Return the raw byte payload."""
        return self.payload

    def to_dict(self) -> dict[str, Any]:
        """Convert command to dictionary representation for service calls."""
        return {
            "frequency": self.frequency,
            "modulation": self.modulation,
            "repeat": self.repeat_count,
            "payload": self.payload.hex(),
        }


def build_relay_command(
    device_id: str,
    state: bool,
    sub_type: int = SUB_RELAY_SWITCH,
) -> bytes:
    """Build a control packet to turn ON or OFF a Quinetic relay.

    Format:
    [SYNC: 0xA4, 0x23] [DEVICE_ID: 2 or 4 bytes] [0x0B] [CHANNEL: 0x01] [SUB: 0x07 or 0x02] [STATE: 0x01/0x00] [CRC16: 2 bytes]
    """
    dev_bytes = parse_device_id(device_id)
    cmd_bytes = bytes([
        CMD_CONTROL,
        0x01,  # Channel 1
        sub_type,
        0x01 if state else 0x00,
    ])
    payload = dev_bytes + cmd_bytes
    crc = crc16_aug_ccitt(payload)
    crc_bytes = bytes([(crc >> 8) & 0xFF, crc & 0xFF])
    return SYNC_WORD + payload + crc_bytes


def build_dimmer_command(
    device_id: str,
    brightness: int | None,
    state: bool = True,
) -> bytes:
    """Build a control packet for a Quinetic dimmer.

    If state is False or brightness is 0, turns off the dimmer.
    If brightness is provided, scales 1..255 to percentage 1..100.
    """
    dev_bytes = parse_device_id(device_id)
    if not state or brightness == 0:
        cmd_bytes = bytes([CMD_CONTROL, 0x01, SUB_RELAY_SWITCH, 0x00])
    elif brightness is not None:
        pct = max(1, min(100, round((brightness / 255.0) * 100)))
        cmd_bytes = bytes([CMD_CONTROL, 0x01, SUB_DIMMER, pct])
    else:
        # Turn ON with existing brightness
        cmd_bytes = bytes([CMD_CONTROL, 0x01, SUB_RELAY_SWITCH, 0x01])

    payload = dev_bytes + cmd_bytes
    crc = crc16_aug_ccitt(payload)
    crc_bytes = bytes([(crc >> 8) & 0xFF, crc & 0xFF])
    return SYNC_WORD + payload + crc_bytes


def build_poll_command(device_id: str) -> bytes:
    """Build a state polling packet for a Quinetic relay or dimmer.

    Hub polls device with: 0x0D, 0x00, 0x55, 0xAA
    """
    dev_bytes = parse_device_id(device_id)
    poll_bytes = bytes([CMD_POLL, 0x00]) + POLL_MAGIC
    payload = dev_bytes + poll_bytes
    crc = crc16_aug_ccitt(payload)
    crc_bytes = bytes([(crc >> 8) & 0xFF, crc & 0xFF])
    return SYNC_WORD + payload + crc_bytes


def decode_packet(data: bytes | str, rssi: float | None = None) -> QuineticPacket | None:
    """Decode an incoming Quinetic RF transmission into a QuineticPacket.

    Accepts raw bytes or hex-encoded string.
    """
    if isinstance(data, str):
        try:
            data = bytes.fromhex(data.strip().replace(" ", "").replace(":", ""))
        except ValueError:
            return None

    if len(data) < 5:
        return None

    # Check for sync word or strip it if present
    sync_idx = data.find(SYNC_WORD)
    if sync_idx != -1:
        packet_data = data[sync_idx + len(SYNC_WORD):]
    else:
        # Sync word might have already been consumed by the hardware receiver
        packet_data = data

    if len(packet_data) < 4:
        return None

    # Separate payload and CRC
    payload = packet_data[:-2]
    received_crc = (packet_data[-2] << 8) | packet_data[-1]

    # Validate CRC (support both AUG-CCITT init 0x1D0F and fallback 0xFFFF / 0x0000)
    calculated_crc = crc16_aug_ccitt(payload, CRC16_AUG_CCITT_INIT)
    if calculated_crc != received_crc:
        # Try alternate initial values in case proxy uses different variant
        if (
            crc16_aug_ccitt(payload, 0xFFFF) != received_crc
            and crc16_aug_ccitt(payload, 0x0000) != received_crc
        ):
            _LOGGER.debug(
                "Quinetic CRC mismatch: calculated 0x%04X, received 0x%04X on payload %s",
                calculated_crc,
                received_crc,
                payload.hex(),
            )
            # We still attempt graceful parsing if payload matches known Quinetic signatures

    # Identify packet structure based on length and command byte
    # Typical payload layouts:
    # 1. Kinetic Switch: [DEVICE_ID: 2 bytes] [ACTION: 1 byte] (total payload 3 bytes)
    #    or [DEVICE_ID: 4 bytes] [ACTION: 1 byte] (total payload 5 bytes)
    # 2. Relay State Reply: [DEVICE_ID: 2 or 4 bytes] [0x0C] [0x01] [SUB] [STATE]
    # 3. Poll Reply: [DEVICE_ID: 2 or 4 bytes] [0x0D] [0x01] [SUB] [STATE_OR_BRIGHTNESS]
    # 4. External Switch Event: [DEVICE_ID: 2 or 4 bytes] [0xA5] [0x01] [SUB] [STATE]

    # Check for command markers (0x0B, 0x0C, 0x0D, 0xA5)
    for cmd_candidate in (CMD_STATE_REPLY, CMD_POLL, CMD_EXTERNAL_EVENT, CMD_CONTROL):
        if cmd_candidate in payload:
            cmd_pos = payload.index(cmd_candidate)
            if cmd_pos >= 2 and len(payload) >= cmd_pos + 4:
                dev_id_bytes = payload[:cmd_pos]
                dev_id = format_device_id(dev_id_bytes)
                channel = payload[cmd_pos + 1]
                sub_type = payload[cmd_pos + 2]
                state_val = payload[cmd_pos + 3]

                is_dimmer = (sub_type == SUB_DIMMER) or (state_val > 1 and state_val <= 100)
                state = state_val > 0
                brightness_pct = state_val if is_dimmer and state else (100 if state else 0)
                brightness_255 = round((brightness_pct / 100.0) * 255) if state else 0

                pkt_type = "relay_state"
                if cmd_candidate == CMD_POLL:
                    pkt_type = "poll_reply"
                elif cmd_candidate == CMD_EXTERNAL_EVENT:
                    pkt_type = "external_event"
                elif is_dimmer:
                    pkt_type = "dimmer_state"

                return QuineticPacket(
                    device_id=dev_id,
                    packet_type=pkt_type,
                    raw_bytes=data,
                    state=state,
                    brightness=brightness_255 if is_dimmer else None,
                    brightness_pct=brightness_pct if is_dimmer else None,
                    button=channel,
                    action=ACTION_TOGGLE,
                    rssi=rssi,
                )

    # If no command marker found, this is a kinetic wall switch or sensor packet!
    # Switch packet payload: [DEVICE_ID: 2 or 4 bytes] [ACTION_BYTE: 1 byte]
    if len(payload) >= 3:
        action_byte = payload[-1]
        dev_id_bytes = payload[:-1]
        dev_id = format_device_id(dev_id_bytes)

        # Decode button and action
        # Common Quinetic action bytes:
        # 0x01 = Button 1 Press, 0x00 / 0x10 = Button 1 Release
        # 0x02 = Button 2 Press, 0x20 = Button 2 Release
        # 0x03 = Button 3 Press, 0x30 = Button 3 Release
        # 0x11 = Button 1 Press, 0x12 = Button 2 Press
        button = 1
        action = ACTION_PRESS

        # Determine button index
        if action_byte in (0x02, 0x12, 0x20):
            button = 2
        elif action_byte in (0x03, 0x13, 0x30):
            button = 3
        elif action_byte in (0x04, 0x14, 0x40):
            button = 4
        else:
            button = 1

        # Determine press vs release
        if action_byte in (0x00, 0x10, 0x20, 0x30, 0x40) or (action_byte & 0x0F == 0):
            action = ACTION_RELEASE
        else:
            action = ACTION_PRESS

        return QuineticPacket(
            device_id=dev_id,
            packet_type="switch",
            raw_bytes=data,
            button=button,
            action=action,
            rssi=rssi,
        )

    return None

