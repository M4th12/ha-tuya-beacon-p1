"""Recovery button for B509Z2 BLE Beacon."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the recovery button."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2RecoveryButton(entry, device)])


class B509Z2RecoveryButton(ButtonEntity):
    """Recover the session and turn the bulb on after it loses power."""

    entity_description = ButtonEntityDescription(
        key="recover_after_power_loss",
        name="Risincronizza e accendi dopo blackout",
        icon="mdi:sync-alert",
    )
    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_recover_after_power_loss"
        self._attr_device_info = device.device_info

    async def async_press(self) -> None:
        """Send the captured bootstrap followed immediately by ON."""
        await self._device.async_recover_after_power_loss()
