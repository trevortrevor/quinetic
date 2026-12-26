"""Constants for the Quinetic RF integration."""

from __future__ import annotations

from typing import Final

try:
    from homeassistant.const import Platform
except ImportError:
    # Fallback for offline testing outside Home Assistant environment
    class Platform:  # type: ignore[no-redef]
        LIGHT = "light"
        EVENT = "event"
        BUTTON = "button"


DOMAIN: Final = "quinetic"

# Platform list
PLATFORMS: Final = [
    Platform.LIGHT,
    Platform.EVENT,
    Platform.BUTTON,
]

# Configuration keys
CONF_PROXY_SENSOR: Final = "proxy_sensor"
CONF_PROXY_TX_SERVICE: Final = "proxy_tx_service"
CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_PAIRING_TIMEOUT: Final = "pairing_timeout"
CONF_DEVICES: Final = "devices"

# Device configuration fields
CONF_DEVICE_ID: Final = "device_id"
CONF_DEVICE_TYPE: Final = "device_type"
CONF_DEVICE_NAME: Final = "name"
CONF_CHANNELS: Final = "channels"
CONF_SUB_TYPE: Final = "sub_type"

# Device types
DEVICE_TYPE_RELAY: Final = "relay"
DEVICE_TYPE_DIMMER: Final = "dimmer"
DEVICE_TYPE_SWITCH: Final = "switch"

DEVICE_TYPES: Final = [
    DEVICE_TYPE_RELAY,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_SWITCH,
]

DEVICE_TYPE_NAMES: Final = {
    DEVICE_TYPE_RELAY: "Quinetic Relay / In-Line Switch",
    DEVICE_TYPE_DIMMER: "Quinetic Dimmer",
    DEVICE_TYPE_SWITCH: "Quinetic Kinetic Switch",
}

# Protocol & Pairing defaults
DEFAULT_POLL_INTERVAL: Final = 60       # Poll relays and dimmers every 60 seconds
DEFAULT_PAIRING_TIMEOUT: Final = 60     # Pairing window duration in seconds
PAIRING_TOGGLE_THRESHOLD: Final = 5     # Listen for 5 toggles to pair new devices
PAIRING_COMPANION_GRACE_SECONDS: Final = 1.5  # Wait after 5th press to capture companion relay/dimmer
PAIRING_COMPANION_MIN_TOGGLES: Final = 3      # Min correlated toggles to co-discover companion

# Protocol framing
SYNC_WORD: Final = bytes([0xA4, 0x23])
CRC16_AUG_CCITT_POLY: Final = 0x1021
CRC16_AUG_CCITT_INIT: Final = 0x1D0F

# Protocol command bytes
CMD_CONTROL: Final = 0x0B
CMD_STATE_REPLY: Final = 0x0C
CMD_POLL: Final = 0x0D
CMD_EXTERNAL_EVENT: Final = 0xA5

# Subcommand types
SUB_RELAY_SWITCH: Final = 0x07
SUB_RELAY_PLUG: Final = 0x02
SUB_DIMMER: Final = 0x08
POLL_MAGIC: Final = bytes([0x55, 0xAA])

# Action codes for switch presses / releases
ACTION_PRESS: Final = "press"
ACTION_RELEASE: Final = "release"
ACTION_TOGGLE: Final = "toggle"

# Services
SERVICE_START_PAIRING: Final = "start_pairing"
SERVICE_STOP_PAIRING: Final = "stop_pairing"
SERVICE_POLL_DEVICE: Final = "poll_device"
SERVICE_PAIR_DEVICE: Final = "pair_device"

# Event & Signal identifiers
EVENT_QUINETIC_DEVICE_PAIRED: Final = "quinetic_device_paired"
EVENT_QUINETIC_SWITCH_PRESS: Final = "quinetic_switch_press"
SIGNAL_DEVICE_UPDATE: Final = "quinetic_device_update_{}"
SIGNAL_PAIRING_PROGRESS: Final = "quinetic_pairing_progress"
