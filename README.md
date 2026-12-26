# Quinetic RF Integration for Home Assistant

Custom integration for Home Assistant that enables control and monitoring of **Quinetic RF devices** (relays, dimmers, and kinetic wall switches) using an **ESP32 paired with a Texas Instruments CC1101 sub-1 GHz transceiver module running ESPHome in hardware packet mode**.

---

## Features

- **Relays and In-Line Switches:**
  - Added as **individual devices** in the Home Assistant device registry.
  - Exposed as native `light` entities (`ColorMode.ONOFF`).
  - Supports turning ON and OFF.
  - **State Polling:** Regularly queried via the Quinetic hub polling protocol (`0x0D, 0x00, 0x55, 0xAA`) to keep state synchronized with physical reality.
  - **Live RF Event Listening:** Reacts instantly to incoming RF packets (including external physical toggle packets `0xA5` or state replies `0x0C`) to update entity states without waiting for the poll cycle.

- **Wireless Dimmers:**
  - Added as **individual devices** with dimmable `light` entities (`ColorMode.BRIGHTNESS`).
  - Controls power state and smooth brightness level (0–100% / 0–255).
  - Actively polled for brightness and on/off status, while also listening for live RF transmissions.

- **Kinetic Wall Switches & Remotes:**
  - Added as **individual devices** with `event` entities (`EventEntity`).
  - Detects **button presses** and **button releases** (e.g. `press`, `release`).
  - Supports native Home Assistant triggers via `event.received` as well as visual device automation triggers.

- **5-Toggle Pairing Mode:**
  - Gives users the option to enter an active pairing mode (via Config Flow, Options Flow, UI Button, or Service).
  - Listens on the RF proxy receiver for **5 consecutive toggles** from a Quinetic device.
  - Automatically identifies the candidate device ID, detects device type, and registers the device in Home Assistant.

---

## Architecture & How It Works

```
┌──────────────────────────────────────┐
│        Quinetic RF Devices           │
│  (Relays, Dimmers, Kinetic Switches) │
└──────────────────┬───────────────────┘
                   │ 433.30 MHz (2-FSK, 100 kbps, Sync 0xA423)
                   ▼
┌────────────────────────────────────────────────────────┐
│      ESP32 + CC1101 Packet-Mode Proxy (ESPHome)        │
│  - Hardware 2-FSK Modulation / Demodulation            │
│  - CRC-16 AUG-CCITT Validation & Burst Debounce        │
│  - Publishes `Quinetic Last Packet` text_sensor        │
│  - Exposes `send_switch` & `send_packet` API Actions   │
└──────────────────┬─────────────────────────────────────┘
                   │ Home Assistant Native API
                   ▼
┌────────────────────────────────────────────────────────┐
│         Quinetic RF Custom Integration                 │
│  - State Listener & Polling Coordinator                │
│  - 5-Toggle Pairing State Machine                      │
│  - CRC16 AUG-CCITT Encoder & Decoder                   │
├────────────────────┬─────────────────┬─────────────────┤
│    Light Platform  │  Event Platform │  Button Platform│
│  (Relays & Dimmers)│(Kinetic Switches│(Pairing Trigger)│
└────────────────────┴─────────────────┴─────────────────┘
```

---

## Hardware Setup: ESP32 + CC1101 RF Proxy

To interact with Quinetic devices, an ESP32 connected to a **CC1101 433 MHz module** serves as your local RF proxy.

### Wiring Diagram

| ESP32 DevKit Pin | CC1101 Module Pin | Description |
| :--- | :--- | :--- |
| **3.3V** | VCC | 3.3V Power (Do NOT use 5V) |
| **GND** | GND | Ground |
| **GPIO18** | SCK / CLK | SPI Clock |
| **GPIO19** | MISO / SO | SPI Master In / Slave Out |
| **GPIO23** | MOSI / SI | SPI Master Out / Slave In |
| **GPIO17** | CSN / CS | SPI Chip Select |
| **GPIO16** | GDO0 | Packet-mode sync / FIFO interrupt |

### ESPHome Configuration

A complete, ready-to-use ESPHome configuration is included in [`esphome/quinetic_cc1101_proxy.yaml`](./esphome/quinetic_cc1101_proxy.yaml). 

The proxy configures the `cc1101` transceiver in hardware **packet mode** (`packet_mode: true`, `packet_length: 12`, `sync1: 0x10`, `sync0: 0xD2`) at **433.30 MHz** with 2-FSK modulation (`100000` baud, `50 kHz` deviation, `325 kHz` filter bandwidth). It validates CRC-16 AUG-CCITT on-device, debounces burst repeats, paces decoded packets through a bounded 32-entry FIFO queue (minimum 150 ms spacing) so rapid switch + relay bursts are all recorded in Home Assistant history, publishes them via the `Quinetic Last Packet` text sensor, and provides `send_switch` / `send_packet` API actions for transmitting commands.

---

## Integration Installation

### Option A: HACS / Home Assistant Marketplace (Recommended)

1. Open **HACS** (or **Marketplace**) in Home Assistant.
2. Open the menu (**⋮**) → **Custom repositories**.
3. Add `https://github.com/trevortrevor/quinetic` with category **Integration**.
4. Search for **Quinetic RF**, click **Download**, and restart Home Assistant.

### Option B: Manual Installation

1. Copy the `custom_components/quinetic` directory into your Home Assistant `<config_dir>/custom_components/` folder:
   ```text
   config/
   └── custom_components/
       └── quinetic/
           ├── __init__.py
           ├── manifest.json
           ├── const.py
           ├── protocol.py
           ├── coordinator.py
           ├── light.py
           ├── event.py
           ├── button.py
           ├── config_flow.py
           ├── device_trigger.py
           ├── services.yaml
           ├── strings.json
           └── translations/
               └── en.json
   ```
2. Restart Home Assistant.
3. In Home Assistant, go to **Settings → Devices & Services → Add Integration**.
4. Search for **Quinetic RF** and follow the on-screen configuration flow.

---

## Configuration & Setup

### Step 1: Link ESPHome Proxy
During the initial configuration flow, select:
* **ESPHome Quinetic Packet Sensor**: Select the `Quinetic Last Packet` sensor exposed by your ESPHome proxy (e.g., `sensor.quinetic_proxy_quinetic_last_packet`). The integration automatically resolves the proxy's `send_packet` / `send_switch` actions from this sensor.
* **Polling Interval**: Default `60` seconds.

### Step 2: Pairing Devices (The 5-Toggle Workflow)
You can pair new Quinetic devices at any time using three simple methods:

1. **Via UI Button on Quinetic Hub:**
   Go to **Devices & Services → Quinetic RF Hub** and press **Start 5-Toggle Pairing Mode**.
2. **Via Config / Options Flow:**
   Click **Configure** on the Quinetic RF integration card and select **Start 5-Toggle Pairing Mode**.
3. **Via Service Call:**
   Call service `quinetic.start_pairing` with an optional timeout (default 60 seconds).

#### Performing the 5 Toggles:
* **For a Kinetic Switch:** Press the switch button **5 times** in succession.
* **For an In-Line Relay / Dimmer:** Press the pairing/control button on the relay unit **5 times** in succession.

Once 5 toggles are detected within the pairing window:
* A notification appears in Home Assistant confirming the paired device.
* The device is added to Home Assistant automatically with its corresponding `light` or `event` entity.

---

## Automations Examples

### 1. Toggle Lights When a Kinetic Switch is Pressed
Following modern Home Assistant best practices, use the `event.received` trigger targeting the switch's `event.*` entity:

```yaml
alias: "Kitchen - Kinetic Switch Toggle"
description: "Toggle kitchen lights when the wireless kinetic switch is pressed"
mode: restart
trigger:
  - trigger: event.received
    target:
      entity_id: event.quinetic_switch_4455
    event_type: press
action:
  - action: light.toggle
    target:
      entity_id: light.kitchen_ceiling_lights
```

### 2. Dim Light While Holding Switch (Press and Release)
```yaml
alias: "Living Room - Dimmer Control"
mode: restart
trigger:
  - trigger: event.received
    target:
      entity_id: event.quinetic_switch_4455
    event_type: press
    id: pressed
  - trigger: event.received
    target:
      entity_id: event.quinetic_switch_4455
    event_type: release
    id: released
action:
  - choose:
      - conditions:
          - condition: trigger
            id: pressed
        sequence:
          - action: light.turn_on
            target:
              entity_id: light.quinetic_dimmer_abcd
            data:
              brightness_step_pct: 20
```

---

## Services

| Service | Description | Parameters |
| :--- | :--- | :--- |
| `quinetic.start_pairing` | Enters 5-toggle pairing mode | `pairing_timeout` (sec), `device_type` (optional: relay, dimmer, switch) |
| `quinetic.stop_pairing` | Stops active pairing session | None |
| `quinetic.poll_device` | Polls state of a specific relay or all relays | `device_id` (optional, hex string) |
| `quinetic.pair_device` | Manually registers a known device ID | `device_id`, `device_type`, `name` |

---

## Verification & Testing

Unit tests for protocol encoding, CRC-16 AUG-CCITT calculation, packet decoding, and 5-toggle pairing simulation can be executed locally:

```bash
python -m unittest tests/test_protocol.py
```

