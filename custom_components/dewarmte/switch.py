"""Schakelaar 'Regeling actief': uit = alleen meekijken, er wordt niets geschreven."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .sensor import main_device


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ControlSwitch(c, entry), ServiceSwitch(c, entry), PlanSwitch(c, entry), VacationSwitch(c, entry),
                        RoomControlSwitch(c, entry), V4SteerSwitch(c, entry), KidsAwaySwitch(c, entry)])


class ControlSwitch(CoordinatorEntity, SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Regeling actief"
    _attr_icon = "mdi:heat-pump"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_control"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.control_enabled

    @property
    def extra_state_attributes(self):
        return {"uitgeschakeld_omdat": self.coordinator.trip_reason}

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_control(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_control(False, "handmatig uitgezet")


class ServiceSwitch(CoordinatorEntity, SwitchEntity):
    """Ontgrendelt de service-instellingen voor 30 minuten; gaat daarna vanzelf uit."""

    _attr_has_entity_name = True
    _attr_name = "Servicemodus"
    _attr_icon = "mdi:lock-open-variant"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_service_mode"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.service_mode

    @property
    def extra_state_attributes(self):
        import time  # noqa: PLC0415
        left = max(0, self.coordinator.service_until - time.monotonic())
        return {"minuten_over": round(left / 60)}

    async def async_turn_on(self, **kwargs) -> None:
        self.coordinator.set_service_mode(True)

    async def async_turn_off(self, **kwargs) -> None:
        self.coordinator.set_service_mode(False)


class PlanSwitch(CoordinatorEntity, SwitchEntity):
    """Prijsslim verwarmen: kamerdoelen (VTherm) en boiler volgen de dynamische prijs."""

    _attr_has_entity_name = True
    _attr_name = "Prijsslim verwarmen"
    _attr_icon = "mdi:cash-clock"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_plan"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.plan_enabled

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_plan(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_plan(False)


class VacationSwitch(CoordinatorEntity, SwitchEntity):
    """Vakantiemodus: alle kamers naar het vakantiedoel, boiler op het vakantie-tapwatersetpoint.

    Met 'Vakantie terug op' ingevuld begint het opwarmen zoveel uur vóór terugkomst en gaat de modus
    op het terugkomstmoment vanzelf uit. De wekelijkse legionella-desinfectie blijft gewoon lopen.
    """

    _attr_has_entity_name = True
    _attr_name = "Vakantiemodus"
    _attr_icon = "mdi:bag-suitcase"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vacation"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.vacation_on

    @property
    def extra_state_attributes(self):
        import time  # noqa: PLC0415
        c = self.coordinator
        start = c.vacation_preheat_from()
        fmt = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else None  # noqa: E731
        return {"verlaagd_nu": c.vacation_active(time.time()), "terug_op": fmt(c.vacation_return),
                "opwarmen_vanaf": fmt(start), "kamerdoel": c.planner.s.vacation_room,
                "tapwater": c.settings.vacation_dhw}

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_vacation(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_vacation(False)


class RoomControlSwitch(CoordinatorEntity, SwitchEntity):
    """Zelflerende kamerregeling: DeWarmte stuurt de TRV-kleppen, de radiatorfans en de aanvoer zelf.

    Uit: de TRV's krijgen hun eigen regeling terug (klep vrij, setpoint = kamerdoel).
    """

    _attr_has_entity_name = True
    _attr_name = "Kamerregeling"
    _attr_icon = "mdi:radiator"
    _unrecorded_attributes = frozenset({"aanvoer", "kamers"})   # groot en wisselt elke minuut

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_room_control"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.room_control

    @property
    def extra_state_attributes(self):
        return self.coordinator.rooms_summary()

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_room_control(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_room_control(False)


class V4SteerSwitch(CoordinatorEntity, SwitchEntity):
    """V4: het 24-uursplan bepaalt pomp aan/uit en aanvoer (alleen als het betrouwbaar is; anders vangnet)."""

    _attr_has_entity_name = True
    _attr_name = "V4-plan stuurt"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_v4_steer"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.v4.steer_on

    @property
    def extra_state_attributes(self):
        active, why = self.coordinator.v4.steer_check()
        return {"stuurt_nu": active, "reden": why}

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.v4.async_set_steer(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.v4.async_set_steer(False)


class KidsAwaySwitch(CoordinatorEntity, SwitchEntity):
    """Kinderen afwezig: kinderkamers (token `kind` in de kamerinstelling) gaan naar hun afwezig-temperatuur.
    Schakelt alleen handmatig; er is geen automatiek die hem aan- of uitzet."""

    _attr_has_entity_name = True
    _attr_name = "Kinderen afwezig"
    _attr_icon = "mdi:human-child"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_kids_away"
        self._attr_device_info = main_device(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.kids_away

    @property
    def extra_state_attributes(self):
        return {"kamers": [r.name for r in self.coordinator.room_cfgs if r.kid]}

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_kids_away(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_kids_away(False)
