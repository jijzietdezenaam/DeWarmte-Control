"""Knop om het uurrapport direct te versturen (handig om meldingen te testen)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .sensor import main_device


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ReportButton(c, entry), DisinfectStart(c, entry), DisinfectStop(c, entry), WeekButton(c, entry),
                        VentStart(c, entry), VentStop(c, entry), MonthButton(c, entry)])
    if c.room_control:
        async_add_entities(RelearnButton(c, entry, cfg) for cfg in c.room_cfgs)


class ReportButton(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Uurrapport nu versturen"
    _attr_icon = "mdi:message-text-clock"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_report_now"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_send_report(force=True)


class DisinfectStart(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Desinfectie starten"
    _attr_icon = "mdi:bacteria-outline"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_disinfect_start"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_start_disinfection()


class DisinfectStop(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Desinfectie stoppen"
    _attr_icon = "mdi:stop-circle-outline"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_disinfect_stop"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_stop_disinfection()


class WeekButton(CoordinatorEntity, ButtonEntity):
    """Tussenstand van het weekrapport versturen (de week loopt gewoon door)."""

    _attr_has_entity_name = True
    _attr_name = "Weekrapport nu versturen"
    _attr_icon = "mdi:calendar-week"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_week_now"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_send_week_report(reset=False)


class VentStart(CoordinatorEntity, ButtonEntity):
    """Watersysteem ontluchten (SunRain 816 bit 4). Alleen in servicemodus."""

    _attr_has_entity_name = True
    _attr_name = "Watersysteem ontluchten"
    _attr_icon = "mdi:air-filter"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vent_start"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_start_vent()


class VentStop(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Ontluchten stoppen"
    _attr_icon = "mdi:stop-circle-outline"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vent_stop"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_stop_vent()


class MonthButton(CoordinatorEntity, ButtonEntity):
    """Tussenstand van het maandrapport (lopende maand) versturen; op de 1e komt het rapport vanzelf."""

    _attr_has_entity_name = True
    _attr_name = "Maandrapport nu versturen"
    _attr_icon = "mdi:calendar-month"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_month_now"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_send_monthly(current=True)


class RelearnButton(CoordinatorEntity, ButtonEntity):
    """Kamermodel opnieuw leren (bijv. na een lange tijd met open raam)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:school-outline"

    def __init__(self, coordinator, entry, cfg) -> None:
        super().__init__(coordinator)
        from homeassistant.const import EntityCategory
        self._attr_entity_category = EntityCategory.CONFIG
        self._key = cfg.key
        self._attr_name = f"Kamermodel opnieuw leren {cfg.name}"
        self._attr_unique_id = f"{entry.entry_id}_relearn_{cfg.key.split('.', 1)[1]}"
        self._attr_device_info = main_device(entry)

    async def async_press(self) -> None:
        await self.coordinator.async_relearn(self._key)
