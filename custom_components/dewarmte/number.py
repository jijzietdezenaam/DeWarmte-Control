"""Service-instellingen: elk schrijfbaar register van SunRain en Pomp T, alleen te wijzigen in servicemodus."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .registers import RAW
from .sensor import UNITS, main_device, slave_device
from .writes import ALLOWED, SERVICE


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    regs = [r for r in RAW if (r.slave, r.addr) in SERVICE and r.bit is None]
    async_add_entities(ServiceNumber(coordinator, entry, r) for r in regs)
    if coordinator.room_control:
        async_add_entities(CalibrationNumber(coordinator, entry, cfg) for cfg in coordinator.room_cfgs)


class ServiceNumber(CoordinatorEntity, NumberEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, coordinator, entry, reg) -> None:
        super().__init__(coordinator)
        self._reg = reg
        self._attr_unique_id = f"{entry.entry_id}_n{reg.slave}_{reg.addr}"
        regulated = " · door regeling beheerd" if (reg.slave, reg.addr) in ALLOWED else ""
        self._attr_name = f"{reg.name} ({reg.addr}){regulated}"[:120]
        self._attr_device_info = slave_device(entry, reg.slave)
        self._attr_native_min_value, self._attr_native_max_value = SERVICE[(reg.slave, reg.addr)]
        unit = UNITS.get(reg.unit, (None, None))[1]
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = "mdi:wrench"

    @property
    def native_value(self):
        return self.coordinator.data["v"].get("raw", {}).get(self._reg.key)

    @property
    def extra_state_attributes(self):
        return {"slave": self._reg.slave, "register": self._reg.addr,
                "servicemodus": self.coordinator.service_mode}

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_service_write(self._reg.slave, self._reg.addr, int(round(value)), self._attr_name)


class CalibrationNumber(CoordinatorEntity, NumberEntity):
    """V4 punt 8: handmeting per kamer. Vul in wat een goede thermometer zegt; 0 wist de correctie."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_step = 0.1
    _attr_native_min_value = 0
    _attr_native_max_value = 35
    _attr_native_unit_of_measurement = "°C"
    _attr_icon = "mdi:thermometer-check"

    def __init__(self, coordinator, entry, cfg) -> None:
        super().__init__(coordinator)
        self._key = cfg.key
        slug = cfg.key.split(".", 1)[1]
        self._attr_unique_id = f"{entry.entry_id}_calib_{slug}"
        self._attr_name = f"Handmeting {cfg.name}"
        self._attr_device_info = main_device(entry)
        self._last = None

    @property
    def native_value(self):
        return self._last

    @property
    def extra_state_attributes(self):
        info = (self.coordinator.room_info.get(self._key) or {}).get("calib") or {}
        return {**info, "uitleg": "Vul de temperatuur van een goede thermometer in (0 = correctie wissen)",
                "laatste_melding": self.coordinator.calib_msg}

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_calibrate(self._key, float(value))
        self._last = float(value)
        self.async_write_ha_state()
