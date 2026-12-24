"""Countdown timer number entity for B509Z2 BLE Beacon."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 countdown timer entity."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2CountdownNumber(entry, device)])


class B509Z2CountdownNumber(NumberEntity):
    """Countdown timer (Tuya DP 7, 0..86400 seconds)."""

    _attr_has_entity_name = True
    _attr_translation_key = "countdown"
    _attr_icon = "mdi:timer-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = 86400
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_assumed_state = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_countdown"
        self._attr_device_info = device.device_info
        self._value = 0.0
        self._unsub_dp: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to DP 7 updates if the bulb emits them."""
        self._unsub_dp = self._device.add_dp_listener(self._handle_dp_update)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from DP updates."""
        if self._unsub_dp is not None:
            self._unsub_dp()
            self._unsub_dp = None

    @callback
    def _handle_dp_update(self, dp_id: int, dp_type: int, dp_data: bytes) -> None:
        """Update countdown value from an incoming DP 7 upload."""
        if dp_id == 7 and dp_type == 2 and len(dp_data) == 4:
            self._value = float(max(0, min(86400, int.from_bytes(dp_data, "big"))))
            self._attr_assumed_state = False
            self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        """Return the last configured countdown value in seconds."""
        return self._value

    async def async_set_native_value(self, value: float) -> None:
        """Send countdown_1 (DP 7) to the bulb."""
        seconds = max(0, min(86400, int(round(value))))
        await self._device.async_send("countdown", seconds)
        self._value = float(seconds)
        self.async_write_ha_state()
