"""Unit tests for the Quinetic RF integration protocol, commands, and pairing."""

import sys
import os
import unittest
from unittest.mock import MagicMock

# Add custom_components to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "custom_components")))

from quinetic.const import (
    ACTION_PRESS,
    ACTION_RELEASE,
    ACTION_TOGGLE,
    CMD_CONTROL,
    CMD_POLL,
    CMD_STATE_REPLY,
    PAIRING_TOGGLE_THRESHOLD,
    SYNC_WORD,
)
from quinetic.protocol import (
    build_dimmer_command,
    build_poll_command,
    build_relay_command,
    crc16_aug_ccitt,
    decode_packet,
    format_device_id,
    parse_device_id,
)


class TestQuineticProtocol(unittest.TestCase):
    """Test suite for Quinetic RF Protocol."""

    def test_crc16_aug_ccitt(self) -> None:
        """Verify CRC-16 AUG-CCITT test vectors."""
        # Standard test vector: '123456789' -> 0xE5CC
        self.assertEqual(crc16_aug_ccitt(b"123456789"), 0xE5CC)

    def test_device_id_formatting(self) -> None:
        """Verify device ID normalization and hex parsing."""
        self.assertEqual(format_device_id("12ab"), "12AB")
        self.assertEqual(format_device_id("0x12AB"), "12AB")
        self.assertEqual(format_device_id("12:AB"), "12AB")
        self.assertEqual(format_device_id(0x12AB), "12AB")
        self.assertEqual(format_device_id(b"\x12\xAB"), "12AB")
        self.assertEqual(parse_device_id("12AB"), bytes([0x12, 0xAB]))

    def test_build_relay_command(self) -> None:
        """Verify building relay ON and OFF commands."""
        # ON command
        pkt_on = build_relay_command("12AB", True)
        self.assertTrue(pkt_on.startswith(SYNC_WORD))
        self.assertEqual(len(pkt_on), 10)  # 2 sync + 2 id + 4 cmd + 2 crc
        decoded_on = decode_packet(pkt_on)
        self.assertIsNotNone(decoded_on)
        self.assertEqual(decoded_on.device_id, "12AB")
        self.assertTrue(decoded_on.state)
        self.assertEqual(decoded_on.packet_type, "relay_state")

        # OFF command
        pkt_off = build_relay_command("12AB", False)
        decoded_off = decode_packet(pkt_off)
        self.assertIsNotNone(decoded_off)
        self.assertEqual(decoded_off.device_id, "12AB")
        self.assertFalse(decoded_off.state)

    def test_build_dimmer_command(self) -> None:
        """Verify building dimmer control commands."""
        # 50% brightness (128 out of 255)
        pkt_dim = build_dimmer_command("ABCD", brightness=128, state=True)
        decoded_dim = decode_packet(pkt_dim)
        self.assertIsNotNone(decoded_dim)
        self.assertEqual(decoded_dim.device_id, "ABCD")
        self.assertTrue(decoded_dim.state)
        self.assertEqual(decoded_dim.brightness_pct, 50)
        self.assertEqual(decoded_dim.brightness, 128)

        # 0% brightness / OFF
        pkt_zero = build_dimmer_command("ABCD", brightness=0, state=False)
        decoded_zero = decode_packet(pkt_zero)
        self.assertIsNotNone(decoded_zero)
        self.assertFalse(decoded_zero.state)

    def test_build_poll_command(self) -> None:
        """Verify building state query / polling command."""
        pkt_poll = build_poll_command("5678")
        self.assertTrue(pkt_poll.startswith(SYNC_WORD))
        # Contains CMD_POLL (0x0D) and POLL_MAGIC (0x55, 0xAA)
        self.assertIn(bytes([CMD_POLL, 0x00, 0x55, 0xAA]), pkt_poll)

    def test_decode_switch_packets(self) -> None:
        """Verify decoding physical kinetic switch press and release packets."""
        # Button 1 Press
        payload_press = bytes([0x44, 0x55, 0x01])
        crc = crc16_aug_ccitt(payload_press)
        pkt_press = SYNC_WORD + payload_press + bytes([(crc >> 8) & 0xFF, crc & 0xFF])

        decoded_press = decode_packet(pkt_press)
        self.assertIsNotNone(decoded_press)
        self.assertEqual(decoded_press.device_id, "4455")
        self.assertEqual(decoded_press.action, ACTION_PRESS)
        self.assertEqual(decoded_press.button, 1)

        # Button 1 Release
        payload_rel = bytes([0x44, 0x55, 0x00])
        crc_rel = crc16_aug_ccitt(payload_rel)
        pkt_rel = SYNC_WORD + payload_rel + bytes([(crc_rel >> 8) & 0xFF, crc_rel & 0xFF])

        decoded_rel = decode_packet(pkt_rel)
        self.assertIsNotNone(decoded_rel)
        self.assertEqual(decoded_rel.device_id, "4455")
        self.assertEqual(decoded_rel.action, ACTION_RELEASE)
        self.assertEqual(decoded_rel.button, 1)

    def test_decode_external_switch_event(self) -> None:
        """Verify decoding relay toggled via external wall switch (0xA5)."""
        payload = bytes([0x99, 0x88, 0xA5, 0x01, 0x01, 0x01])  # Toggled ON
        crc = crc16_aug_ccitt(payload)
        pkt = SYNC_WORD + payload + bytes([(crc >> 8) & 0xFF, crc & 0xFF])

        decoded = decode_packet(pkt)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.device_id, "9988")
        self.assertEqual(decoded.packet_type, "external_event")
        self.assertTrue(decoded.state)

    def test_5_toggle_pairing_simulation(self) -> None:
        """Verify the 5-toggle pairing state machine logic."""
        from quinetic.coordinator import QuineticCoordinator
        from quinetic.const import CONF_TRANSMITTER, CONF_RECEIVER, CONF_DEVICES

        # Mock minimal Home Assistant and ConfigEntry
        hass = MagicMock()
        entry = MagicMock()
        entry.data = {
            CONF_TRANSMITTER: "radio_frequency.test_tx",
            CONF_RECEIVER: "radio_frequency.test_rx",
            CONF_DEVICES: [],
        }
        entry.options = {}
        entry.entry_id = "test_entry_123"

        coordinator = QuineticCoordinator(hass, entry)
        coordinator.start_pairing_mode(timeout=30)
        self.assertTrue(coordinator.pairing_active)

        dev_id = "E1E2"
        # Simulate 5 toggle packets with debounce intervals
        for toggle_i in range(1, PAIRING_TOGGLE_THRESHOLD + 1):
            sw_payload = bytes([0xE1, 0xE2, 0x01])
            crc = crc16_aug_ccitt(sw_payload)
            pkt_bytes = SYNC_WORD + sw_payload + bytes([(crc >> 8) & 0xFF, crc & 0xFF])
            packet = decode_packet(pkt_bytes)
            self.assertIsNotNone(packet)

            # Advance time slightly to simulate separate toggle actions
            coordinator._pairing_last_toggle_time[dev_id] = 0.0
            coordinator._handle_pairing_packet(packet)

        # After 5 toggles, device should be paired!
        self.assertIsNotNone(coordinator._pairing_discovered_device)
        self.assertEqual(coordinator._pairing_discovered_device["device_id"], "E1E2")
        self.assertFalse(coordinator.pairing_active)



if __name__ == "__main__":
    unittest.main()
