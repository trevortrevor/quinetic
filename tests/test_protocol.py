"""Unit tests for the Quinetic RF integration protocol, commands, and pairing."""

import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Add custom_components to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "custom_components")))

import quinetic as quinetic_init
from quinetic import coordinator as quinetic_coordinator
from quinetic.const import (
    ACTION_PRESS,
    ACTION_RELEASE,
    CMD_EXTERNAL_EVENT,
    CMD_POLL,
    CMD_STATE_REPLY,
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_DEVICE_TYPE,
    CONF_PROXY_SENSOR,
    CONF_SUB_TYPE,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_RELAY,
    DEVICE_TYPE_SWITCH,
    PAIRING_TOGGLE_THRESHOLD,
    SUB_DIMMER,
    SUB_RELAY_PLUG,
    SYNC_WORD,
)
from quinetic.coordinator import QuineticCoordinator
from quinetic.protocol import (
    build_dimmer_command,
    build_poll_command,
    build_relay_command,
    build_switch_command,
    crc16_aug_ccitt,
    decode_packet,
    decode_proxy_json,
    format_device_id,
    parse_device_id,
)


class _FakeTimerHandle:
    """Non-callable stand-in for asyncio.TimerHandle."""

    def __init__(self, cb: object = None) -> None:
        self.cancelled = False
        self.cb = cb

    def cancel(self) -> None:
        self.cancelled = True


class TestQuineticProtocol(unittest.TestCase):
    """Test suite for Quinetic RF Protocol."""

    def test_crc16_aug_ccitt(self) -> None:
        """Verify CRC-16 AUG-CCITT test vectors."""
        self.assertEqual(crc16_aug_ccitt(b"123456789"), 0xE5CC)

    def test_device_id_formatting(self) -> None:
        """Verify device ID normalization and hex parsing."""
        self.assertEqual(format_device_id("12ab"), "12AB")
        self.assertEqual(format_device_id("0x12AB"), "12AB")
        self.assertEqual(format_device_id("12:AB"), "12AB")
        self.assertEqual(format_device_id(0x12AB), "12AB")
        self.assertEqual(format_device_id(b"\x12\xAB"), "12AB")
        self.assertEqual(parse_device_id("12AB"), bytes([0x12, 0xAB]))

    def test_build_switch_command(self) -> None:
        """Verify building 5-byte packet-mode switch command."""
        pkt = build_switch_command("CF52", 0x04)
        self.assertEqual(len(pkt), 5)
        self.assertEqual(pkt[:3], bytes([0xCF, 0x52, 0x04]))
        decoded = decode_packet(pkt)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.device_id, "CF52")
        self.assertEqual(decoded.action, ACTION_PRESS)
        self.assertEqual(decoded.button, 1)
        self.assertEqual(decoded.action_code, 0x04)

    def test_build_relay_command(self) -> None:
        """Verify building relay ON and OFF commands."""
        pkt_on = build_relay_command("12AB", True)
        self.assertTrue(pkt_on.startswith(SYNC_WORD))
        self.assertEqual(len(pkt_on), 10)  # 2 sync + 2 id + 4 cmd + 2 crc
        decoded_on = decode_packet(pkt_on)
        self.assertIsNotNone(decoded_on)
        self.assertEqual(decoded_on.device_id, "12AB")
        self.assertTrue(decoded_on.state)
        self.assertEqual(decoded_on.packet_type, "relay_state")

        pkt_off = build_relay_command("12AB", False)
        decoded_off = decode_packet(pkt_off)
        self.assertIsNotNone(decoded_off)
        self.assertEqual(decoded_off.device_id, "12AB")
        self.assertFalse(decoded_off.state)

    def test_build_dimmer_command(self) -> None:
        """Verify building dimmer control commands."""
        pkt_dim = build_dimmer_command("ABCD", brightness=128, state=True)
        decoded_dim = decode_packet(pkt_dim)
        self.assertIsNotNone(decoded_dim)
        self.assertEqual(decoded_dim.device_id, "ABCD")
        self.assertTrue(decoded_dim.state)
        self.assertEqual(decoded_dim.brightness_pct, 50)
        self.assertEqual(decoded_dim.brightness, 128)

        pkt_zero = build_dimmer_command("ABCD", brightness=0, state=False)
        decoded_zero = decode_packet(pkt_zero)
        self.assertIsNotNone(decoded_zero)
        self.assertFalse(decoded_zero.state)

    def test_build_poll_command(self) -> None:
        """Verify building state query / polling command."""
        pkt_poll = build_poll_command("5678")
        self.assertTrue(pkt_poll.startswith(SYNC_WORD))
        self.assertIn(bytes([CMD_POLL, 0x00, 0x55, 0xAA]), pkt_poll)

    def test_decode_switch_packets(self) -> None:
        """Verify decoding physical kinetic switch press and release packets."""
        # Button 1 Press (0x01 and real hardware 0x04)
        for action_byte in (0x01, 0x04):
            payload_press = bytes([0x44, 0x55, action_byte])
            crc = crc16_aug_ccitt(payload_press)
            pkt_press = SYNC_WORD + payload_press + bytes([(crc >> 8) & 0xFF, crc & 0xFF])

            decoded_press = decode_packet(pkt_press)
            self.assertIsNotNone(decoded_press)
            self.assertEqual(decoded_press.device_id, "4455")
            self.assertEqual(decoded_press.action, ACTION_PRESS)
            self.assertEqual(decoded_press.button, 1)
            self.assertEqual(decoded_press.action_code, action_byte)

        # Button 1 Release (0x00 and real hardware 0xC0)
        for rel_byte in (0x00, 0xC0):
            payload_rel = bytes([0x44, 0x55, rel_byte])
            crc_rel = crc16_aug_ccitt(payload_rel)
            pkt_rel = SYNC_WORD + payload_rel + bytes([(crc_rel >> 8) & 0xFF, crc_rel & 0xFF])

            decoded_rel = decode_packet(pkt_rel)
            self.assertIsNotNone(decoded_rel)
            self.assertEqual(decoded_rel.device_id, "4455")
            self.assertEqual(decoded_rel.action, ACTION_RELEASE)
            self.assertEqual(decoded_rel.button, 1)
            self.assertEqual(decoded_rel.action_code, rel_byte)

    def test_decode_external_switch_event(self) -> None:
        """Verify decoding relay toggled via external wall switch (0xA5)."""
        payload = bytes([0x99, 0x88, 0xA5, 0x01, 0x01, 0x01])
        crc = crc16_aug_ccitt(payload)
        pkt = SYNC_WORD + payload + bytes([(crc >> 8) & 0xFF, crc & 0xFF])

        decoded = decode_packet(pkt)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.device_id, "9988")
        self.assertEqual(decoded.packet_type, "external_event")
        self.assertTrue(decoded.state)

    def test_decode_proxy_json(self) -> None:
        """Verify parsing ESPHome Quinetic Last Packet JSON payloads."""
        seq, press_pkt = decode_proxy_json(
            '{"seq":7,"id":"CF52","type":"switch","action":"press","button":1,"code":"04","raw":"CF52041234","rssi":-58.5,"lqi":40}'
        )
        self.assertEqual(seq, 7)
        self.assertIsNotNone(press_pkt)
        self.assertEqual(press_pkt.device_id, "CF52")
        self.assertEqual(press_pkt.action, ACTION_PRESS)
        self.assertEqual(press_pkt.button, 1)
        self.assertEqual(press_pkt.action_code, 0x04)
        self.assertAlmostEqual(press_pkt.rssi, -58.5)

        seq_rel, rel_pkt = decode_proxy_json(
            '{"seq":8,"id":"CF52","type":"switch","action":"release","button":1,"code":"C0","raw":"CF52C0ABCD","rssi":-59.0,"lqi":41}'
        )
        self.assertEqual(seq_rel, 8)
        self.assertIsNotNone(rel_pkt)
        self.assertEqual(rel_pkt.device_id, "CF52")
        self.assertEqual(rel_pkt.action, ACTION_RELEASE)
        self.assertEqual(rel_pkt.action_code, 0xC0)

        self.assertEqual(decode_proxy_json("unknown"), (None, None))
        self.assertEqual(decode_proxy_json("unavailable"), (None, None))
        self.assertEqual(decode_proxy_json("not-json"), (None, None))

        seq_dim, dim_pkt = decode_proxy_json(
            '{"seq":9,"id":"11223344","type":"dimmer_state","action":"toggle","button":1,"cmd":"A5","sub":"08","state":true,"brightness":128,"brightness_pct":50,"raw":"11223344A5010832ABCD","rssi":-61.0,"lqi":55}'
        )
        self.assertEqual(seq_dim, 9)
        self.assertIsNotNone(dim_pkt)
        self.assertEqual(dim_pkt.device_id, "11223344")
        self.assertEqual(dim_pkt.packet_type, "dimmer_state")
        self.assertEqual(dim_pkt.cmd, CMD_EXTERNAL_EVENT)
        self.assertEqual(dim_pkt.sub_type, SUB_DIMMER)
        self.assertEqual(dim_pkt.brightness, 128)
        self.assertTrue(dim_pkt.is_toggle)

        seq_poll_req, poll_req_pkt = decode_proxy_json(
            '{"seq":10,"id":"11223344","type":"poll_request","cmd":"0D","sub":"55"}'
        )
        self.assertEqual(seq_poll_req, 10)
        self.assertIsNotNone(poll_req_pkt)
        self.assertEqual(poll_req_pkt.packet_type, "poll_request")
        self.assertIsNone(poll_req_pkt.state)
        self.assertFalse(poll_req_pkt.is_toggle)

    def test_decode_10byte_relay_dimmer_and_poll_request(self) -> None:
        """Verify 10-byte frames decode relays, dimmers, IDs containing command bytes, and poll requests."""
        # 4-byte ID containing 0x0C and 0x0D bytes alongside 0xA5 external relay event
        relay_payload = bytes([0x0C, 0x0D, 0x12, 0x34, CMD_EXTERNAL_EVENT, 0x01, 0x07, 0x01])
        relay_crc = crc16_aug_ccitt(relay_payload)
        relay_pkt = decode_packet(
            SYNC_WORD + relay_payload + bytes([(relay_crc >> 8) & 0xFF, relay_crc & 0xFF])
        )
        self.assertIsNotNone(relay_pkt)
        self.assertEqual(relay_pkt.device_id, "0C0D1234")
        self.assertEqual(relay_pkt.packet_type, "external_event")
        self.assertTrue(relay_pkt.state)
        self.assertEqual(relay_pkt.cmd, CMD_EXTERNAL_EVENT)
        self.assertEqual(relay_pkt.sub_type, 0x07)

        # 10-byte dimmer state packet (50%) and OFF packet with sub=0x08
        dim_payload = bytes([0x11, 0x22, 0x33, 0x44, CMD_STATE_REPLY, 0x01, SUB_DIMMER, 50])
        dim_crc = crc16_aug_ccitt(dim_payload)
        dim_pkt = decode_packet(
            dim_payload + bytes([(dim_crc >> 8) & 0xFF, dim_crc & 0xFF])
        )
        self.assertIsNotNone(dim_pkt)
        self.assertEqual(dim_pkt.device_id, "11223344")
        self.assertEqual(dim_pkt.packet_type, "dimmer_state")
        self.assertTrue(dim_pkt.state)
        self.assertEqual(dim_pkt.brightness_pct, 50)
        self.assertEqual(dim_pkt.cmd, CMD_STATE_REPLY)
        self.assertEqual(dim_pkt.sub_type, SUB_DIMMER)

        # 10-byte poll reply vs gateway poll request (0x0D 0x00 0x55 0xAA)
        reply_payload = bytes([0x55, 0x66, 0x77, 0x88, CMD_POLL, 0x01, 0x07, 0x01])
        reply_crc = crc16_aug_ccitt(reply_payload)
        reply_pkt = decode_packet(
            reply_payload + bytes([(reply_crc >> 8) & 0xFF, reply_crc & 0xFF])
        )
        self.assertIsNotNone(reply_pkt)
        self.assertEqual(reply_pkt.packet_type, "poll_reply")
        self.assertTrue(reply_pkt.state)
        self.assertEqual(reply_pkt.cmd, CMD_POLL)

        req_payload = bytes([0x55, 0x66, 0x77, 0x88, CMD_POLL, 0x00, 0x55, 0xAA])
        req_crc = crc16_aug_ccitt(req_payload)
        req_pkt = decode_packet(
            req_payload + bytes([(req_crc >> 8) & 0xFF, req_crc & 0xFF])
        )
        self.assertIsNotNone(req_pkt)
        self.assertEqual(req_pkt.packet_type, "poll_request")
        self.assertIsNone(req_pkt.state)
        self.assertFalse(req_pkt.is_toggle)

    def test_5_toggle_pairing_ignores_releases_and_deduplicates_seq(self) -> None:
        """Verify 5-toggle pairing counts 5 presses, cancels TimerHandle cleanly, and adds the device."""
        handles: list[_FakeTimerHandle] = []

        def fake_call_later(_delay: float, cb: object) -> _FakeTimerHandle:
            handle = _FakeTimerHandle(cb)
            handles.append(handle)
            return handle

        created_tasks: list[object] = []

        hass = MagicMock()
        hass.loop.call_later.side_effect = fake_call_later
        hass.config_entries.async_reload = AsyncMock()
        hass.async_create_task.side_effect = created_tasks.append

        entry = MagicMock()
        entry.data = {
            CONF_PROXY_SENSOR: "sensor.quinetic_proxy_quinetic_last_packet",
            CONF_DEVICES: [],
        }
        entry.options = {}
        entry.entry_id = "test_entry_123"

        coordinator = QuineticCoordinator(hass, entry)
        coordinator.start_pairing_mode(timeout=30)
        coordinator.start_pairing_mode(timeout=30)
        self.assertEqual(len(handles), 2)
        self.assertTrue(handles[0].cancelled)
        self.assertFalse(handles[1].cancelled)
        self.assertTrue(coordinator.pairing_active)

        dev_id = "E1E2"
        # Simulate 4 press+release pairs first -> should count only 4 presses, NOT pair early
        for idx in range(1, PAIRING_TOGGLE_THRESHOLD):
            press_event = MagicMock()
            press_event.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{idx * 2 - 1},"id":"{dev_id}","type":"switch","action":"press","button":1,"code":"04","raw":"E1E2040000"}}'
                )
            }
            coordinator._pairing_last_toggle_time[dev_id] = 0.0
            coordinator._async_handle_proxy_state_event(press_event)

            # Duplicate seq should be ignored
            coordinator._pairing_last_toggle_time[dev_id] = 0.0
            coordinator._async_handle_proxy_state_event(press_event)

            # Release (0xC0) should be ignored for pairing count
            rel_event = MagicMock()
            rel_event.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{idx * 2},"id":"{dev_id}","type":"switch","action":"release","button":1,"code":"C0","raw":"E1E2C00000"}}'
                )
            }
            coordinator._pairing_last_toggle_time[dev_id] = 0.0
            coordinator._async_handle_proxy_state_event(rel_event)

        self.assertTrue(coordinator.pairing_active)
        self.assertIsNone(coordinator._pairing_discovered_device)
        self.assertEqual(len(coordinator._pairing_toggles[dev_id]), PAIRING_TOGGLE_THRESHOLD - 1)

        # 5th press schedules the companion grace-window finalize timer
        fifth_press = MagicMock()
        fifth_press.data = {
            "new_state": MagicMock(
                state=f'{{"seq":9,"id":"{dev_id}","type":"switch","action":"press","button":1,"code":"04","raw":"E1E2040000"}}'
            )
        }
        coordinator._pairing_last_toggle_time[dev_id] = 0.0
        coordinator._async_handle_proxy_state_event(fifth_press)

        self.assertEqual(len(handles), 3)
        self.assertIs(coordinator._unsub_pairing_finalize_timer, handles[2])
        self.assertTrue(coordinator.pairing_active)

        # Fire finalize callback after grace window
        handles[2].cb()

        self.assertIsNotNone(coordinator._pairing_discovered_device)
        self.assertEqual(coordinator._pairing_discovered_device["device_id"], "E1E2")
        self.assertTrue(handles[1].cancelled)
        self.assertIsNone(coordinator._unsub_pairing_timer)
        self.assertIsNone(coordinator._unsub_pairing_finalize_timer)
        self.assertFalse(coordinator.pairing_active)
        hass.bus.async_fire.assert_any_call(
            "quinetic_device_paired",
            {
                "device_id": "E1E2",
                "device_type": "switch",
                "toggle_count": PAIRING_TOGGLE_THRESHOLD,
            },
        )
        self.assertEqual(len(created_tasks), 1)

        asyncio.run(created_tasks[0])
        hass.config_entries.async_update_entry.assert_called_once()
        updated_data = hass.config_entries.async_update_entry.call_args.kwargs["data"]
        self.assertEqual(len(updated_data[CONF_DEVICES]), 1)
        self.assertEqual(updated_data[CONF_DEVICES][0]["device_id"], "E1E2")
        self.assertEqual(updated_data[CONF_DEVICES][0]["device_type"], "switch")
        hass.config_entries.async_reload.assert_awaited_once_with("test_entry_123")

    def test_5_toggle_switch_pairing_co_discovers_companion_dimmer(self) -> None:
        """Verify 5-toggle switch pairing co-discovers a correlated dimmer while ignoring noise and gateway polls."""
        handles: list[_FakeTimerHandle] = []

        def fake_call_later(_delay: float, cb: object) -> _FakeTimerHandle:
            handle = _FakeTimerHandle(cb)
            handles.append(handle)
            return handle

        created_tasks: list[object] = []

        hass = MagicMock()
        hass.loop.call_later.side_effect = fake_call_later
        hass.config_entries.async_reload = AsyncMock()
        hass.async_create_task.side_effect = created_tasks.append

        entry = MagicMock()
        entry.data = {
            CONF_PROXY_SENSOR: "sensor.quinetic_proxy_quinetic_last_packet",
            CONF_DEVICES: [],
        }
        entry.options = {}
        entry.entry_id = "test_entry_companion"

        coordinator = QuineticCoordinator(hass, entry)
        coordinator.start_pairing_mode(timeout=30)

        seq = 0
        # 6 unchanged background gateway poll_reply packets from unrelated relay 55667788 -> ignored
        for _ in range(6):
            seq += 1
            poll_evt = MagicMock()
            poll_evt.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{seq},"id":"55667788","type":"poll_reply","action":"toggle","button":1,"cmd":"0D","sub":"07","state":false}}'
                )
            }
            coordinator._pairing_last_toggle_time["55667788"] = 0.0
            coordinator._async_handle_proxy_state_event(poll_evt)

        # 1 unrelated toggle from relay 99887766 -> below companion threshold (3)
        seq += 1
        unrelated_evt = MagicMock()
        unrelated_evt.data = {
            "new_state": MagicMock(
                state=f'{{"seq":{seq},"id":"99887766","type":"external_event","action":"toggle","button":1,"cmd":"A5","sub":"07","state":true}}'
            )
        }
        coordinator._pairing_last_toggle_time["99887766"] = 0.0
        coordinator._async_handle_proxy_state_event(unrelated_evt)

        # First 4 presses of switch CF52 + first 4 responses from companion dimmer 11223344
        for idx in range(4):
            seq += 1
            sw_evt = MagicMock()
            sw_evt.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{seq},"id":"CF52","type":"switch","action":"press","button":1,"code":"04"}}'
                )
            }
            coordinator._pairing_last_toggle_time["CF52"] = 0.0
            coordinator._async_handle_proxy_state_event(sw_evt)

            seq += 1
            dim_state = "true" if idx % 2 == 0 else "false"
            dim_bri = ', "brightness":128, "brightness_pct":50' if idx % 2 == 0 else ""
            dim_evt = MagicMock()
            dim_evt.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{seq},"id":"11223344","type":"external_event","action":"toggle","button":1,"cmd":"A5","sub":"08","state":{dim_state}{dim_bri}}}'
                )
            }
            coordinator._pairing_last_toggle_time["11223344"] = 0.0
            coordinator._async_handle_proxy_state_event(dim_evt)

        # 5th press of switch CF52 starts grace window
        seq += 1
        sw5_evt = MagicMock()
        sw5_evt.data = {
            "new_state": MagicMock(
                state=f'{{"seq":{seq},"id":"CF52","type":"switch","action":"press","button":1,"code":"04"}}'
            )
        }
        coordinator._pairing_last_toggle_time["CF52"] = 0.0
        coordinator._async_handle_proxy_state_event(sw5_evt)
        self.assertEqual(len(handles), 2)
        self.assertTrue(coordinator.pairing_active)

        # Companion dimmer's 5th response (OFF with sub="08") arrives DURING the grace window!
        seq += 1
        dim5_evt = MagicMock()
        dim5_evt.data = {
            "new_state": MagicMock(
                state=f'{{"seq":{seq},"id":"11223344","type":"external_event","action":"toggle","button":1,"cmd":"A5","sub":"08","state":false}}'
            )
        }
        coordinator._pairing_last_toggle_time["11223344"] = 0.0
        coordinator._async_handle_proxy_state_event(dim5_evt)

        # Fire finalize callback after grace window
        handles[1].cb()

        self.assertFalse(coordinator.pairing_active)
        self.assertEqual(len(created_tasks), 1)
        asyncio.run(created_tasks[0])

        hass.config_entries.async_update_entry.assert_called_once()
        updated_devices = hass.config_entries.async_update_entry.call_args.kwargs["data"][CONF_DEVICES]
        self.assertEqual(len(updated_devices), 2)
        by_id = {d[CONF_DEVICE_ID]: d for d in updated_devices}
        self.assertEqual(by_id["CF52"][CONF_DEVICE_TYPE], DEVICE_TYPE_SWITCH)
        self.assertEqual(by_id["11223344"][CONF_DEVICE_TYPE], DEVICE_TYPE_DIMMER)
        self.assertEqual(by_id["11223344"][CONF_SUB_TYPE], SUB_DIMMER)
        self.assertNotIn("99887766", by_id)
        self.assertNotIn("55667788", by_id)
        hass.config_entries.async_reload.assert_awaited_once_with("test_entry_companion")

    def test_repairing_existing_switch_adds_companion_relay_and_preserves_subtype(self) -> None:
        """Verify re-pairing a known switch adds its companion relay without duplicating the switch."""
        handles: list[_FakeTimerHandle] = []

        def fake_call_later(_delay: float, cb: object) -> _FakeTimerHandle:
            handle = _FakeTimerHandle(cb)
            handles.append(handle)
            return handle

        created_tasks: list[object] = []

        hass = MagicMock()
        hass.loop.call_later.side_effect = fake_call_later
        hass.config_entries.async_reload = AsyncMock()
        hass.services.async_services.return_value = {
            "esphome": {"quinetic_proxy_send_packet": object()}
        }
        hass.services.async_call = AsyncMock()
        hass.async_create_task.side_effect = created_tasks.append

        entry = MagicMock()
        entry.data = {
            CONF_PROXY_SENSOR: "sensor.quinetic_proxy_quinetic_last_packet",
            CONF_DEVICES: [
                {
                    CONF_DEVICE_ID: "CF52",
                    CONF_DEVICE_TYPE: DEVICE_TYPE_SWITCH,
                    "name": "Quinetic Switch CF52",
                }
            ],
        }
        entry.options = {}
        entry.entry_id = "test_entry_repair"

        coordinator = QuineticCoordinator(hass, entry)
        coordinator.start_pairing_mode(timeout=30)

        seq = 0
        for idx in range(5):
            seq += 1
            sw_evt = MagicMock()
            sw_evt.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{seq},"id":"CF52","type":"switch","action":"press","button":1,"code":"04"}}'
                )
            }
            coordinator._pairing_last_toggle_time["CF52"] = 0.0
            coordinator._async_handle_proxy_state_event(sw_evt)

            if idx < 4:
                seq += 1
                rel_evt = MagicMock()
                rel_evt.data = {
                    "new_state": MagicMock(
                        state=f'{{"seq":{seq},"id":"AABBCCDD","type":"external_event","action":"toggle","button":1,"cmd":"A5","sub":"02","state":true}}'
                    )
                }
                coordinator._pairing_last_toggle_time["AABBCCDD"] = 0.0
                coordinator._async_handle_proxy_state_event(rel_evt)

        handles[1].cb()
        self.assertEqual(len(created_tasks), 1)
        asyncio.run(created_tasks[0])

        hass.config_entries.async_update_entry.assert_called_once()
        updated_devices = hass.config_entries.async_update_entry.call_args.kwargs["data"][CONF_DEVICES]
        self.assertEqual([d[CONF_DEVICE_ID] for d in updated_devices], ["CF52", "AABBCCDD"])
        self.assertEqual(updated_devices[1][CONF_DEVICE_TYPE], DEVICE_TYPE_RELAY)
        self.assertEqual(updated_devices[1][CONF_SUB_TYPE], SUB_RELAY_PLUG)
        hass.config_entries.async_reload.assert_awaited_once_with("test_entry_repair")

        # Verify async_set_relay_state preserves learned sub_type (0x02) on TX
        entry.data[CONF_DEVICES] = updated_devices
        coord2 = QuineticCoordinator(hass, entry)
        asyncio.run(coord2.async_setup())
        if len(created_tasks) > 1:
            created_tasks[1].close()
        asyncio.run(coord2.async_set_relay_state("AABBCCDD", True))
        hass.services.async_call.assert_awaited_once()
        tx_payload = hass.services.async_call.call_args.args[2]["payload"]
        self.assertTrue(tx_payload.startswith("AABBCCDD0B010201"))

    def test_pairing_timer_cancel_on_stop_and_unload(self) -> None:
        """Verify stop_pairing_mode and async_unload cancel both pairing and finalize TimerHandles."""
        handles: list[_FakeTimerHandle] = []

        def fake_call_later(_delay: float, cb: object) -> _FakeTimerHandle:
            handle = _FakeTimerHandle(cb)
            handles.append(handle)
            return handle

        hass = MagicMock()
        hass.loop.call_later.side_effect = fake_call_later

        entry = MagicMock()
        entry.data = {
            CONF_PROXY_SENSOR: "sensor.quinetic_proxy_quinetic_last_packet",
            CONF_DEVICES: [],
        }
        entry.options = {}
        entry.entry_id = "test_entry_cancel"

        coordinator = QuineticCoordinator(hass, entry)
        coordinator.start_pairing_mode(timeout=30)
        # Trigger 5 presses to also schedule the finalize grace-window timer
        for idx in range(5):
            pkt = MagicMock()
            pkt.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{idx + 1},"id":"E1E2","type":"switch","action":"press","button":1,"code":"04"}}'
                )
            }
            coordinator._pairing_last_toggle_time["E1E2"] = 0.0
            coordinator._async_handle_proxy_state_event(pkt)

        self.assertEqual(len(handles), 2)
        coordinator.stop_pairing_mode()
        self.assertTrue(handles[0].cancelled)
        self.assertTrue(handles[1].cancelled)
        self.assertIsNone(coordinator._unsub_pairing_timer)
        self.assertIsNone(coordinator._unsub_pairing_finalize_timer)
        self.assertFalse(coordinator.pairing_active)

        coordinator.start_pairing_mode(timeout=30)
        for idx in range(5):
            pkt = MagicMock()
            pkt.data = {
                "new_state": MagicMock(
                    state=f'{{"seq":{idx + 10},"id":"E1E2","type":"switch","action":"press","button":1,"code":"04"}}'
                )
            }
            coordinator._pairing_last_toggle_time["E1E2"] = 0.0
            coordinator._async_handle_proxy_state_event(pkt)

        self.assertEqual(len(handles), 4)
        asyncio.run(coordinator.async_unload())
        self.assertTrue(handles[2].cancelled)
        self.assertTrue(handles[3].cancelled)
        self.assertIsNone(coordinator._unsub_pairing_timer)
        self.assertIsNone(coordinator._unsub_pairing_finalize_timer)
        self.assertFalse(coordinator.pairing_active)

    def test_resolve_esphome_service_via_entity_registry_and_fallback(self) -> None:
        """Verify deterministic ESPHome TX service resolution via entity registry and fallback."""
        hass = MagicMock()
        hass.services.async_services.return_value = {
            "esphome": {
                "other_device_send_packet": object(),
                "other_device_send_switch": object(),
                "quinetic_proxy_send_packet": object(),
                "quinetic_proxy_send_switch": object(),
            }
        }

        entry = MagicMock()
        entry.data = {
            CONF_PROXY_SENSOR: "sensor.dining_room_quinetic_proxy_quinetic_last_packet",
            CONF_DEVICES: [],
        }
        entry.options = {}
        entry.entry_id = "test_entry_resolve"

        coordinator = QuineticCoordinator(hass, entry)

        # 1. Entity registry + ESPHome config entry resolves even when sensor is renamed
        renamed_entry = MagicMock()
        renamed_entry.data = {
            CONF_PROXY_SENSOR: "sensor.custom_renamed_rf_sensor",
            CONF_DEVICES: [],
        }
        renamed_entry.options = {}
        renamed_entry.entry_id = "test_entry_renamed"
        renamed_coordinator = QuineticCoordinator(hass, renamed_entry)

        reg_entity = MagicMock(config_entry_id="esphome_cfg_1")
        mock_er_mod = MagicMock()
        mock_er_mod.async_get.return_value.async_get.return_value = reg_entity
        hass.config_entries.async_get_entry.return_value = MagicMock(
            data={"device_name": "quinetic-proxy"}
        )

        with patch.object(quinetic_coordinator, "er", mock_er_mod):
            self.assertEqual(
                coordinator._resolve_esphome_service("_send_packet"),
                ("esphome", "quinetic_proxy_send_packet"),
            )
            self.assertEqual(
                coordinator._resolve_esphome_service("_send_switch"),
                ("esphome", "quinetic_proxy_send_switch"),
            )
            self.assertEqual(
                renamed_coordinator._resolve_esphome_service("_send_packet"),
                ("esphome", "quinetic_proxy_send_packet"),
            )
            self.assertEqual(
                renamed_coordinator._resolve_esphome_service("_send_switch"),
                ("esphome", "quinetic_proxy_send_switch"),
            )

        # 2. Fallback slug matching when entity registry is unavailable
        with patch.object(quinetic_coordinator, "er", None):
            self.assertEqual(
                coordinator._resolve_esphome_service("_send_packet"),
                ("esphome", "quinetic_proxy_send_packet"),
            )
            self.assertEqual(
                coordinator._resolve_esphome_service("_send_switch"),
                ("esphome", "quinetic_proxy_send_switch"),
            )

    def test_plain_relay_ack_subtype_01_normalizes_to_02_for_tx(self) -> None:
        """Verify 0x0C ack packets with sub=0x01 normalize to SUB_RELAY_PLUG (0x02) for TX."""
        created_tasks: list[object] = []
        hass = MagicMock()
        hass.services.async_services.return_value = {
            "esphome": {"quinetic_proxy_send_packet": object()}
        }
        hass.services.async_call = AsyncMock()
        hass.async_create_task.side_effect = created_tasks.append

        entry = MagicMock()
        entry.data = {
            CONF_PROXY_SENSOR: "sensor.quinetic_proxy_quinetic_last_packet",
            CONF_DEVICES: [
                {
                    CONF_DEVICE_ID: "001E785F",
                    CONF_DEVICE_TYPE: DEVICE_TYPE_RELAY,
                    "name": "Quinetic Relay 785F",
                    CONF_SUB_TYPE: SUB_RELAY_PLUG,
                }
            ],
        }
        entry.options = {}
        entry.entry_id = "test_entry_sub01"

        coordinator = QuineticCoordinator(hass, entry)
        asyncio.run(coordinator.async_setup())
        for coro in created_tasks:
            coro.close()

        # Simulate receiving a 0x0C reply with sub="01" (observed on plain Quinetic relays/plugs)
        ack_evt = MagicMock()
        ack_evt.data = {
            "new_state": MagicMock(
                state='{"seq":101,"id":"001E785F","type":"relay_state","action":"toggle","button":1,"cmd":"0C","sub":"01","state":false}'
            )
        }
        coordinator._async_handle_proxy_state_event(ack_evt)

        # Stored TX sub_type must normalize 0x01 -> 0x02 (SUB_RELAY_PLUG), never overwrite with 0x01
        self.assertEqual(coordinator.device_states["001E785F"]["sub_type"], SUB_RELAY_PLUG)

        asyncio.run(coordinator.async_set_relay_state("001E785F", True))
        tx_on_payload = hass.services.async_call.call_args.args[2]["payload"]
        self.assertTrue(tx_on_payload.startswith("001E785F0B010201"))

        asyncio.run(coordinator.async_set_relay_state("001E785F", False))
        tx_off_payload = hass.services.async_call.call_args.args[2]["payload"]
        self.assertTrue(tx_off_payload.startswith("001E785F0B010200"))

    def test_handle_pair_device_survives_reload_dict_mutation(self) -> None:
        """Verify handle_pair_device snapshots hass.data[DOMAIN] before awaiting reload."""
        registered: dict[str, object] = {}

        def fake_register(_domain: str, service: str, handler: object, **_kwargs: object) -> None:
            registered[service] = handler

        hass = MagicMock()
        hass.data = {}
        hass.services.async_register.side_effect = fake_register

        with patch.object(quinetic_init, "vol", MagicMock()), patch.object(
            quinetic_init, "cv", MagicMock()
        ):
            self.assertTrue(asyncio.run(quinetic_init.async_setup(hass, {})))

        coord = MagicMock()

        async def simulate_reload(_device_data: dict[str, object]) -> None:
            # Mimic async_unload_entry popping and async_setup_entry re-inserting the entry key
            hass.data["quinetic"].pop("entry_1")
            hass.data["quinetic"]["entry_temp"] = {}
            hass.data["quinetic"].pop("entry_temp")
            hass.data["quinetic"]["entry_1"] = {"coordinator": coord}

        coord.async_add_device = AsyncMock(side_effect=simulate_reload)
        hass.data["quinetic"] = {"entry_1": {"coordinator": coord}}

        call = MagicMock()
        call.data = {
            CONF_DEVICE_ID: "ab:cd",
            CONF_DEVICE_TYPE: DEVICE_TYPE_SWITCH,
            "name": "Test Switch",
        }
        pair_handler = registered["pair_device"]
        asyncio.run(pair_handler(call))

        coord.async_add_device.assert_awaited_once_with(
            {
                CONF_DEVICE_ID: "ABCD",
                CONF_DEVICE_TYPE: DEVICE_TYPE_SWITCH,
                "name": "Test Switch",
            }
        )


if __name__ == "__main__":
    unittest.main()
