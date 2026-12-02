"""V4 punt 10: 'Aanpassing noteren' – een aanpassing aan huis of installatie vastleggen (bijv. 'kelderplafond
geïsoleerd'). Het verbruik per graaddag wordt dan 28 dagen ervoor en erna vergeleken."""
from __future__ import annotations

import time

from homeassistant.components.text import TextEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .sensor import main_device


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MarkText(hass.data[DOMAIN][entry.entry_id], entry)])


class MarkText(CoordinatorEntity, TextEntity):
    _attr_has_entity_name = True
    _attr_name = "Aanpassing noteren"
    _attr_icon = "mdi:note-edit-outline"
    _attr_native_max = 100

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_v4_mark"
        self._attr_device_info = main_device(entry)

    @property
    def native_value(self) -> str | None:
        m = self.coordinator.gd.marks
        return f"{m[-1][0]}: {m[-1][1]}" if m else ""

    async def async_set_value(self, value: str) -> None:
        await self.coordinator.async_mark(value)
        self.async_write_ha_state()
