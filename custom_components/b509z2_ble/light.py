"""Light platform for B509Z2 BLE Beacon."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import B509Z2Device
from .const import DOMAIN

MIN_KELVIN = 2000
MAX_KELVIN = 6500
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 light."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2Light(entry, device)])


class B509Z2Light(LightEntity, RestoreEntity):
    """B509Z2 RGB+CCT light controlled by Tuya Beacon P1 advertisements."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.HS}
    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN
    _attr_assumed_state = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._entry = entry
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_light"
        self._attr_device_info = device.device_info
        self._is_on = False
        self._color_mode = ColorMode.COLOR_TEMP
        self._brightness = 255
        self._color_temp_kelvin = MAX_KELVIN
        self._hs_color: tuple[float, float] = (0.0, 100.0)
        self._unsub_dp: Callable[[], None] | None = None
        self._unsub_conn: Callable[[], None] | None = None

    def _apply_saved_attributes(self, attrs: dict[str, Any]) -> None:
        """Restore color mode, brightness, Kelvin, and HS color from a saved dict."""
        if (brightness := attrs.get("brightness")) is not None:
            self._brightness = max(0, min(255, int(brightness)))
        if (kelvin := attrs.get("color_temp_kelvin")) is not None:
            self._color_temp_kelvin = max(MIN_KELVIN, min(MAX_KELVIN, int(kelvin)))
        if (
            isinstance(hs_color := attrs.get("hs_color"), (list, tuple))
            and len(hs_color) == 2
        ):
            self._hs_color = (
                float(hs_color[0]) % 360.0,
                max(0.0, min(100.0, float(hs_color[1]))),
            )
        color_mode = attrs.get("color_mode")
        if color_mode == ColorMode.HS:
            self._color_mode = ColorMode.HS
        elif color_mode == ColorMode.COLOR_TEMP:
            self._color_mode = ColorMode.COLOR_TEMP

    def _save_state(self) -> None:
        """Persist light state so the last color/mode survives off states and restarts."""
        self.hass.async_create_task(
            self._device.async_save_light_state(
                {
                    "is_on": self._is_on,
                    "color_mode": str(self._color_mode),
                    "brightness": self._brightness,
                    "color_temp_kelvin": self._color_temp_kelvin,
                    "hs_color": list(self._hs_color),
                }
            )
        )

    async def async_added_to_hass(self) -> None:
        """Restore last state and subscribe to DP upload and reachability updates."""
        await super().async_added_to_hass()
        if (saved := self._device.light_state) is not None:
            if isinstance(saved.get("is_on"), bool):
                self._is_on = saved["is_on"]
            self._apply_saved_attributes(saved)
        elif (last_state := await self.async_get_last_state()) is not None:
            self._is_on = last_state.state == STATE_ON
            self._apply_saved_attributes(dict(last_state.attributes))
        self._unsub_dp = self._device.add_dp_listener(self._handle_dp_update)
        self._unsub_conn = self._device.add_connectivity_listener(
            self._handle_connectivity_change
        )

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from DP upload and connectivity updates."""
        if self._unsub_dp is not None:
            self._unsub_dp()
            self._unsub_dp = None
        if self._unsub_conn is not None:
            self._unsub_conn()
            self._unsub_conn = None

    @callback
    def _handle_connectivity_change(self, online: bool) -> None:
        """Update assumed light state when the bulb goes offline or returns online."""
        if self._is_on == online:
            return
        self._is_on = online
        self._attr_assumed_state = True
        _LOGGER.info(
            "Updating light state to %s based on bulb reachability",
            "on" if online else "off",
        )
        self._save_state()
        self.async_write_ha_state()

    @callback
    def _handle_dp_update(self, dp_id: int, dp_type: int, dp_data: bytes) -> None:
        """Apply a decoded Tuya P1 DP upload report to Home Assistant state."""
        updated = False
        if dp_id == 1 and dp_type == 1 and len(dp_data) == 1:
            self._is_on = dp_data[0] != 0
            updated = True
        elif dp_id == 2 and dp_type == 4 and len(dp_data) == 1:
            if dp_data[0] == 0:
                self._color_mode = ColorMode.COLOR_TEMP
                updated = True
            elif dp_data[0] == 1:
                self._color_mode = ColorMode.HS
                updated = True
        elif dp_id == 3 and dp_type == 2 and len(dp_data) == 4:
            raw = max(10, min(1000, int.from_bytes(dp_data, "big")))
            self._brightness = round((raw - 10) * 255 / 990)
            updated = True
        elif dp_id == 4 and dp_type == 2 and len(dp_data) == 4:
            raw = max(0, min(1000, int.from_bytes(dp_data, "big")))
            self._color_temp_kelvin = round(
                MIN_KELVIN + raw * (MAX_KELVIN - MIN_KELVIN) / 1000
            )
            updated = True
        elif dp_id == 11 and dp_type == 0 and len(dp_data) == 4:
            hue = int.from_bytes(dp_data[0:2], "big") % 360
            sat = max(0, min(100, dp_data[2]))
            val = max(0, min(100, dp_data[3]))
            self._hs_color = (float(hue), float(sat))
            self._brightness = round(val * 255 / 100)
            self._color_mode = ColorMode.HS
            updated = True
        if updated:
            self._attr_assumed_state = False
            self._save_state()
            self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        """Return power state."""
        return self._is_on

    @property
    def color_mode(self) -> ColorMode:
        """Return active color mode (color_temp or hs)."""
        return self._color_mode

    @property
    def brightness(self) -> int:
        """Return brightness (0..255)."""
        return self._brightness

    @property
    def color_temp_kelvin(self) -> int:
        """Return color temperature in Kelvin."""
        return self._color_temp_kelvin

    @property
    def hs_color(self) -> tuple[float, float]:
        """Return hue/saturation tuple (0..360, 0..100)."""
        return self._hs_color

    async def _async_send_color(self) -> None:
        hue = round(self._hs_color[0]) % 360
        sat = max(0, min(100, round(self._hs_color[1])))
        val = max(1, min(100, round(self._brightness * 100 / 255)))
        await self._device.async_send("color", (hue, sat, val))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on and optionally set color, brightness, and/or color temperature."""
        brightness = kwargs.get("brightness")
        kelvin = kwargs.get("color_temp_kelvin")
        hs_color = kwargs.get("hs_color")
        if not self._is_on or (brightness is None and kelvin is None and hs_color is None):
            await self._device.async_send("on")

        if hs_color is not None:
            if self._color_mode != ColorMode.HS:
                await self._device.async_send("work_mode", 1)
                self._color_mode = ColorMode.HS
            self._hs_color = (float(hs_color[0]) % 360.0, max(0.0, min(100.0, float(hs_color[1]))))
            if brightness is not None:
                self._brightness = int(brightness)
            await self._async_send_color()
        elif kelvin is not None:
            if self._color_mode != ColorMode.COLOR_TEMP:
                await self._device.async_send("work_mode", 0)
                self._color_mode = ColorMode.COLOR_TEMP
            kelvin = max(MIN_KELVIN, min(MAX_KELVIN, int(kelvin)))
            value = round((kelvin - MIN_KELVIN) * 1000 / (MAX_KELVIN - MIN_KELVIN))
            await self._device.async_send("temperature", value)
            self._color_temp_kelvin = kelvin
            if brightness is not None:
                b_value = round(10 + int(brightness) * 990 / 255)
                await self._device.async_send("brightness", b_value)
                self._brightness = int(brightness)
        elif brightness is not None:
            self._brightness = int(brightness)
            if self._color_mode == ColorMode.HS:
                await self._async_send_color()
            else:
                b_value = round(10 + self._brightness * 990 / 255)
                await self._device.async_send("brightness", b_value)

        self._is_on = True
        self._save_state()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        await self._device.async_send("off")
        self._is_on = False
        self._save_state()
        self.async_write_ha_state()
