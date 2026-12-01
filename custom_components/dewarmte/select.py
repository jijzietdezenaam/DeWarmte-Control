"""Keuzelijst 'V4-plan doel': waarop het 24-uursplan stuurt (kWh, euro's of euro's met kWh als scheidsrechter)."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .house import OBJ_EUR, OBJ_EUR_KWH, OBJ_KWH
from .sensor import main_device

LABELS = {OBJ_KWH: "Zo min mogelijk kWh", OBJ_EUR: "Zo goedkoop mogelijk",
          OBJ_EUR_KWH: "Goedkoopst, bij gelijkspel zuinigst"}
BY_LABEL = {v: k for k, v in LABELS.items()}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([ObjectiveSelect(hass.data[DOMAIN][entry.entry_id], entry)])


class ObjectiveSelect(CoordinatorEntity, SelectEntity):
    _attr_has_entity_name = True
    _attr_name = "V4-plan doel"
    _attr_icon = "mdi:target-variant"
    _attr_options = list(LABELS.values())

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_v4_objective"
        self._attr_device_info = main_device(entry)

    @property
    def current_option(self) -> str | None:
        return LABELS.get(self.coordinator.v4.objective)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.v4.async_set_objective(BY_LABEL[option])
