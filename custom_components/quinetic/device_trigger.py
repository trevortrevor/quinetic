"""Device automation triggers for Quinetic switches."""

from __future__ import annotations

from typing import Any
import voluptuous as vol

from homeassistant.components.device_automation import (
    DEVICE_TRIGGER_BASE_SCHEMA,
)
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_DOMAIN,
    CONF_PLATFORM,
    CONF_TYPE,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .const import (
    ACTION_PRESS,
    ACTION_RELEASE,
    CONF_DEVICE_TYPE,
    DEVICE_TYPE_SWITCH,
    DOMAIN,
    EVENT_QUINETIC_SWITCH_PRESS,
)

TRIGGER_TYPES = {
    "button_1_press": "Button 1 pressed",
    "button_1_release": "Button 1 released",
    "button_2_press": "Button 2 pressed",
    "button_2_release": "Button 2 released",
}

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_TYPE): vol.In(TRIGGER_TYPES.keys()),
    }
)


async def async_get_triggers(
    hass: HomeAssistant, device_id: str
) -> list[dict[str, Any]]:
    """Return a list of triggers for Quinetic switch devices."""
    device_registry = dr.async_get(hass)
    device = device_registry.async_get(device_id)

    if not device:
        return []

    # Check if this device is a Quinetic switch
    is_switch = any(
        ident[0] == DOMAIN and bool(device.model) and "switch" in device.model.lower()
        for ident in device.identifiers
    )

    if not is_switch:
        return []

    return [
        {
            CONF_PLATFORM: "device",
            CONF_DEVICE_ID: device_id,
            CONF_DOMAIN: DOMAIN,
            CONF_TYPE: trigger_type,
        }
        for trigger_type in TRIGGER_TYPES
    ]


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: Any,
    trigger_info: Any,
) -> CALLBACK_TYPE:
    """Attach a trigger to Home Assistant."""
    trigger_type = config[CONF_TYPE]
    parts = trigger_type.split("_")
    button = int(parts[1])
    action_type = parts[2]

    event_data: dict[str, Any] = {
        "button": button,
        "action": action_type,
    }
    device = dr.async_get(hass).async_get(config[CONF_DEVICE_ID])
    if device:
        for domain, identifier in device.identifiers:
            if domain == DOMAIN and not identifier.endswith("_hub"):
                event_data["device_id"] = identifier
                break

    event_config = event_trigger.TRIGGER_SCHEMA(
        {
            event_trigger.CONF_PLATFORM: "event",
            event_trigger.CONF_EVENT_TYPE: f"{DOMAIN}_switch_event",
            event_trigger.CONF_EVENT_DATA: event_data,
        }
    )

    return await event_trigger.async_attach_trigger(
        hass, event_config, action, trigger_info, platform_type="device"
    )

