"""Config flow for Tuya Beacon P1 (B509Z2)."""

from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_ADAPTER,
    CONF_COUNTER,
    CONF_KEY,
    CONF_MAC,
    CONF_NAME,
    CONF_PREFIX,
    DEFAULT_ADAPTER,
    DEFAULT_COUNTER,
    DEFAULT_NAME,
    DOMAIN,
)
from .protocol import format_mac, normalize_mac, prefix_from_mac


def _validate(data: dict) -> str | None:
    try:
        normalize_mac(data[CONF_MAC])
    except ValueError:
        return "invalid_mac"
    try:
        if len(data[CONF_KEY].encode("ascii")) != 16:
            return "invalid_key"
        counter_raw = str(data.get(CONF_COUNTER, DEFAULT_COUNTER)).strip() or "0"
        if not 0 <= int(counter_raw, 0) <= 0xFFFFFF:
            return "invalid_counter"
        if int(data[CONF_ADAPTER]) < 0:
            return "invalid_adapter"
    except (UnicodeEncodeError, ValueError):
        return "invalid_input"
    return None


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle Tuya Beacon P1 configuration."""

    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if error := _validate(user_input):
                errors["base"] = error
            else:
                mac_bytes = normalize_mac(user_input[CONF_MAC])
                mac_str = format_mac(mac_bytes)
                prefix = prefix_from_mac(mac_bytes)
                unique_id = f"{user_input[CONF_ADAPTER]}:{mac_str}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                title = user_input.pop(CONF_NAME)
                counter_raw = str(user_input.get(CONF_COUNTER, DEFAULT_COUNTER)).strip() or "0"
                entry_data = {
                    CONF_MAC: mac_str,
                    CONF_KEY: user_input[CONF_KEY],
                    CONF_PREFIX: prefix,
                    CONF_COUNTER: int(counter_raw, 0),
                    CONF_ADAPTER: int(user_input[CONF_ADAPTER]),
                }
                return self.async_create_entry(title=title, data=entry_data)

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_MAC): str,
                vol.Required(CONF_KEY): str,
                vol.Optional(CONF_ADAPTER, default=DEFAULT_ADAPTER): vol.Coerce(int),
                vol.Optional(CONF_COUNTER, default=str(DEFAULT_COUNTER)): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)
