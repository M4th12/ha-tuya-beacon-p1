"""Heartbeat connectivity binary sensor for B509Z2 BLE Beacon."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from . import B509Z2Device
from .const import DOMAIN

_CHECK_INTERVAL = timedelta(seconds=15)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 connectivity binary sensor."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2OnlineSensor(entry, device)])


class B509Z2OnlineSensor(BinarySensorEntity):
    """Reflect whether a verified 0xD007 heartbeat arrived recently."""

    _attr_has_entity_name = True
    _attr_name = "Raggiungibile"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_online"
        self._attr_device_info = device.device_info
        self._last_state: bool | None = None
        self._unsub_hb: Callable[[], None] | None = None
        self._unsub_timer: Callable[[], None] | None = None

    @property
    def is_on(self) -> bool:
        """Return True if the bulb sent a heartbeat within the timeout."""
        return self._device.is_online

    async def async_added_to_hass(self) -> None:
        """Subscribe to heartbeat notifications and periodic timeout checks."""
        self._last_state = self._device.is_online
        self._unsub_hb = self._device.add_heartbeat_listener(self._refresh)
        self._unsub_timer = async_track_time_interval(
            self.hass, self._refresh, _CHECK_INTERVAL
        )

    async def async_will_remove_from_hass(self) -> None:
        """Clean up callbacks."""
        if self._unsub_hb is not None:
            self._unsub_hb()
            self._unsub_hb = None
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    @callback
    def _refresh(self, *_args: object) -> None:
        """Write state only when connectivity changes."""
        current = self._device.is_online
        if current != self._last_state:
            self._last_state = current
            self.async_write_ha_state()
