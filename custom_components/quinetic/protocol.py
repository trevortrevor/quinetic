"""Low-level Quinetic RF protocol encoder and decoder.

Implements CC1101 packet framing, CRC16 AUG-CCITT checksum calculation,
ESPHome packet-mode JSON decoding, command generation for relays/dimmers/switches,
poll requests, and switch press/release decoding.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging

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
    POLL_MAGIC,
    SUB_DIMMER,
    SUB_RELAY_SWITCH,
    SYNC_WORD,
)

_LOGGER = logging.getLogger(__name__)


def crc16_aug_ccitt(data: bytes, init: int = CRC16_AUG_CCITT_INIT) -> int:
    """Calculate CRC-16 AUG-CCITT over the provided byte sequence.

    Polynomial: 0x1021 (x^16 + x^12 + x^5 + 1)
    Initial Value: 0x1D0F
    Reflect In/Out: False
    Xor Out: 0x0000
    """
    crc = init
    for byte in data:
        crc ^= byte << 8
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
    packet_type: str  # "switch", "relay_state", "dimmer_state", "poll_reply", "poll_request", "external_event", "unknown_10b"
    raw_bytes: bytes
    state: bool | None = None
    brightness: int | None = None  # 1..255 (scaled for Home Assistant)
    brightness_pct: int | None = None  # 1..100
    button: int = 1
    action: str | None = None  # "press", "release", "toggle"
    action_code: int | None = None
    cmd: int | None = None
    sub_type: int | None = None
    rssi: float | None = None

    @property
    def is_toggle(self) -> bool:
        """Return True if this packet represents a user toggle action."""
        if self.packet_type in ("poll_request", "unknown_10b") or self.action == ACTION_RELEASE:
            return False
        if self.action in (ACTION_PRESS, ACTION_TOGGLE):
            return True
        if self.state is not None:
            return True
        return False


def build_switch_command(device_id: str, action_byte: int = 0x04) -> bytes:
    """Build a 5-byte packet-mode switch frame without the hardware sync word.

    Format (matches CC1101 packet_length: 5 after 0xA4 0x23 sync word):
    [DEVICE_ID: 2 bytes] [ACTION: 1 byte] [CRC16: 2 bytes]
    """
    dev_bytes = parse_device_id(device_id)
    payload = dev_bytes + bytes([action_byte & 0xFF])
    crc = crc16_aug_ccitt(payload)
    crc_bytes = bytes([(crc >> 8) & 0xFF, crc & 0xFF])
    return payload + crc_bytes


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
        # Sync word already consumed by CC1101 packet mode hardware
        packet_data = data

    if len(packet_data) < 4:
        return None

    # Separate payload and CRC
    payload = packet_data[:-2]
    received_crc = (packet_data[-2] << 8) | packet_data[-1]

    # Validate CRC (support both AUG-CCITT init 0x1D0F and fallback 0xFFFF / 0x0000)
    calculated_crc = crc16_aug_ccitt(payload, CRC16_AUG_CCITT_INIT)
    if calculated_crc != received_crc:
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

    # Check for command markers (0x0B, 0x0C, 0x0D, 0xA5) at fixed offset [-4] on 6- or 8-byte payloads
    if len(payload) in (6, 8) and payload[-4] in (
        CMD_STATE_REPLY,
        CMD_POLL,
        CMD_EXTERNAL_EVENT,
        CMD_CONTROL,
    ):
        cmd_pos = len(payload) - 4
        cmd_candidate = payload[cmd_pos]
        dev_id_bytes = payload[:cmd_pos]
        dev_id = format_device_id(dev_id_bytes)
        channel = payload[cmd_pos + 1]
        sub_type = payload[cmd_pos + 2]
        state_val = payload[cmd_pos + 3]

        if (
            cmd_candidate == CMD_POLL
            and channel == 0x00
            and sub_type == 0x55
            and state_val == 0xAA
        ):
            return QuineticPacket(
                device_id=dev_id,
                packet_type="poll_request",
                raw_bytes=data,
                state=None,
                button=0,
                action=None,
                cmd=cmd_candidate,
                sub_type=sub_type,
                rssi=rssi,
            )

        is_dimmer = (sub_type == SUB_DIMMER) or (1 < state_val <= 100)
        state = state_val > 0
        brightness_pct = state_val if is_dimmer and state else (100 if state else 0)
        brightness_255 = round((brightness_pct / 100.0) * 255) if state else 0

        if is_dimmer:
            pkt_type = "dimmer_state"
        elif cmd_candidate == CMD_POLL:
            pkt_type = "poll_reply"
        elif cmd_candidate == CMD_EXTERNAL_EVENT:
            pkt_type = "external_event"
        else:
            pkt_type = "relay_state"

        return QuineticPacket(
            device_id=dev_id,
            packet_type=pkt_type,
            raw_bytes=data,
            state=state,
            brightness=brightness_255 if is_dimmer else None,
            brightness_pct=brightness_pct if is_dimmer else None,
            button=channel,
            action=ACTION_TOGGLE,
            cmd=cmd_candidate,
            sub_type=sub_type,
            rssi=rssi,
        )

    # Kinetic wall switch packet: [DEVICE_ID: 2 or 4 bytes] [ACTION_BYTE: 1 byte]
    if len(payload) >= 3:
        action_byte = payload[-1]
        dev_id_bytes = payload[:-1]
        dev_id = format_device_id(dev_id_bytes)

        if action_byte in (0x02, 0x12, 0x20):
            button = 2
        elif action_byte in (0x03, 0x13, 0x30):
            button = 3
        elif action_byte in (0x08, 0x14, 0x40):
            button = 4
        else:
            button = 1

        if action_byte in (0x00, 0x10, 0x20, 0x30, 0x40, 0xC0) or (action_byte & 0x0F == 0):
            action = ACTION_RELEASE
        else:
            action = ACTION_PRESS

        return QuineticPacket(
            device_id=dev_id,
            packet_type="switch",
            raw_bytes=data,
            button=button,
            action=action,
            action_code=action_byte,
            rssi=rssi,
        )

    return None


def _parse_hex_byte(raw_val: object) -> int | None:
    """Parse an optional hex string or integer byte value."""
    if isinstance(raw_val, str):
        try:
            return int(raw_val.replace("0x", "").strip(), 16)
        except ValueError:
            return None
    if isinstance(raw_val, int) and not isinstance(raw_val, bool):
        return raw_val
    return None


def decode_proxy_json(payload_str: str) -> tuple[int | None, QuineticPacket | None]:
    """Parse JSON emitted by the ESPHome CC1101 packet-mode proxy text sensor.

    Expected format:
    {"seq":1,"id":"CF52","type":"switch","action":"press","button":1,"code":"04","raw":"CF52041234","rssi":-55.0,"lqi":42}
    """
    if not payload_str or payload_str in ("unknown", "unavailable"):
        return None, None

    try:
        data = json.loads(payload_str)
    except (ValueError, TypeError):
        return None, None

    if not isinstance(data, dict):
        return None, None

    seq_raw = data.get("seq")
    seq = int(seq_raw) if isinstance(seq_raw, (int, float)) else None

    raw_hex = data.get("raw") or data.get("payload")
    raw_bytes = b""
    if isinstance(raw_hex, str) and raw_hex:
        try:
            raw_bytes = bytes.fromhex(raw_hex.strip().replace(" ", "").replace(":", ""))
        except ValueError:
            raw_bytes = b""

    rssi_raw = data.get("rssi")
    rssi = float(rssi_raw) if isinstance(rssi_raw, (int, float)) else None
    cmd = _parse_hex_byte(data.get("cmd"))
    sub_type = _parse_hex_byte(data.get("sub"))

    dev_id_raw = data.get("id")
    pkt_type = data.get("type")
    if isinstance(dev_id_raw, str) and dev_id_raw:
        dev_id = format_device_id(dev_id_raw)
        if pkt_type == "poll_request":
            return seq, QuineticPacket(
                device_id=dev_id,
                packet_type="poll_request",
                raw_bytes=raw_bytes,
                state=None,
                button=0,
                action=None,
                cmd=cmd,
                sub_type=sub_type,
                rssi=rssi,
            )

        action_raw = data.get("action")
        if isinstance(action_raw, str):
            action_code = _parse_hex_byte(data.get("code"))
            button_raw = data.get("button", 1)
            button = int(button_raw) if isinstance(button_raw, (int, float)) else 1

            state_raw = data.get("state")
            state = bool(state_raw) if isinstance(state_raw, bool) else None
            brightness_raw = data.get("brightness")
            brightness = int(brightness_raw) if isinstance(brightness_raw, (int, float)) else None
            brightness_pct_raw = data.get("brightness_pct")
            brightness_pct = (
                int(brightness_pct_raw) if isinstance(brightness_pct_raw, (int, float)) else None
            )

            return seq, QuineticPacket(
                device_id=dev_id,
                packet_type=str(pkt_type or "switch"),
                raw_bytes=raw_bytes,
                state=state,
                brightness=brightness,
                brightness_pct=brightness_pct,
                button=button,
                action=action_raw,
                action_code=action_code,
                cmd=cmd,
                sub_type=sub_type,
                rssi=rssi,
            )

    if raw_bytes:
        return seq, decode_packet(raw_bytes, rssi=rssi)

    return seq, None
