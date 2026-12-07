"""Config flow en opties."""
from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (CONF_BASIS, CONF_CAPPED, CONF_ROOM_CFG, CONF_COLD_EXCLUDE, CONF_DOWN_TOPIC, CONF_NOTIFY, CONF_PRESENCE, CONF_PERSONS, CONF_DASH_TARGET, CONF_RETURN, CONF_PRICE_SERVICE, CONF_SCHEDULES, PLAN_FIELDS, PLAN_TIMES, CONF_OUTDOOR, CONF_PRICE, CONF_PRICE_LEVEL, CONF_ROOMS, CONF_TRV_ROOMS,
                    CONF_UP_TOPIC, DOMAIN, SETTING_FIELDS)
from .engine import Settings
from .planner import PlanSettings
from .roomcfg import ROOM

try:                                   # Home Assistant 2025.3+: subitems per kamer
    from homeassistant.config_entries import ConfigSubentryFlow
    from homeassistant.data_entry_flow import section
except ImportError:                    # pragma: no cover - oudere versies
    ConfigSubentryFlow = object
    section = None


def _entity_schema(defaults: dict) -> dict:
    def ent(domain, multiple=False):
        return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain, multiple=multiple))

    def sug(key):
        return {"suggested_value": defaults.get(key)}

    return {
        vol.Required(CONF_ROOMS, default=defaults.get(CONF_ROOMS, [])): ent("climate", True),
        vol.Optional(CONF_TRV_ROOMS, description=sug(CONF_TRV_ROOMS)): ent("climate", True),
        vol.Optional(CONF_OUTDOOR, description=sug(CONF_OUTDOOR)): ent("sensor"),
        vol.Optional(CONF_PRICE, description=sug(CONF_PRICE)): ent("sensor"),
        vol.Optional(CONF_PRICE_LEVEL, description=sug(CONF_PRICE_LEVEL)): ent("sensor"),
        vol.Optional(CONF_NOTIFY, description=sug(CONF_NOTIFY)): selector.TextSelector(),
        vol.Optional(CONF_PRESENCE, description=sug(CONF_PRESENCE)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["input_boolean", "binary_sensor", "group", "person", "zone"])),
        vol.Optional(CONF_PERSONS, description=sug(CONF_PERSONS)): ent("person", True),
        vol.Optional(CONF_DASH_TARGET, description=sug(CONF_DASH_TARGET)): selector.TextSelector(),
        vol.Optional(CONF_RETURN, description=sug(CONF_RETURN)): ent("input_datetime"),
        vol.Optional(CONF_PRICE_SERVICE, description={"suggested_value": defaults.get(CONF_PRICE_SERVICE, "tibber.get_prices")}):
            selector.TextSelector(),
        vol.Optional(CONF_SCHEDULES, description=sug(CONF_SCHEDULES)): selector.TextSelector(
            selector.TextSelectorConfig(multiline=True)),
        vol.Optional(CONF_COLD_EXCLUDE, description={"suggested_value": defaults.get(
            CONF_COLD_EXCLUDE, [e for e in defaults.get(CONF_ROOMS, []) if "toilet" in e])}): ent("climate", True),
        vol.Optional(CONF_CAPPED, description={"suggested_value": defaults.get(
            CONF_CAPPED, [e for e in defaults.get(CONF_ROOMS, []) if "slaapkamer" in e])}): ent("climate", True),
        vol.Optional(CONF_ROOM_CFG, description=sug(CONF_ROOM_CFG)): selector.TextSelector(
            selector.TextSelectorConfig(multiline=True)),
    }


class DeWarmteConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict = {}

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        errors = {}
        if user_input is not None:
            up, down = user_input[CONF_UP_TOPIC].strip(), user_input[CONF_DOWN_TOPIC].strip()
            if not up or not down or up == down:
                errors["base"] = "invalid_topics"
            else:
                self._data = {CONF_UP_TOPIC: up, CONF_DOWN_TOPIC: down}
                return await self.async_step_entities()
        schema = vol.Schema({vol.Required(CONF_UP_TOPIC): str, vol.Required(CONF_DOWN_TOPIC): str})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_entities(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(title="DeWarmte", data={**self._data, **user_input})
        return self.async_show_form(step_id="entities", data_schema=vol.Schema(_entity_schema({})))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return DeWarmteOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry):
        return {ROOM: RoomSubentryFlow}


class DeWarmteOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        current = {**self.config_entry.data, **self.config_entry.options}
        defaults = Settings.from_dict(current)
        schema = _entity_schema(current)
        schema[vol.Required(CONF_BASIS, default=defaults.setpoint_basis)] = selector.SelectSelector(
            selector.SelectSelectorConfig(options=["supply", "return"], translation_key="setpoint_basis"))
        for key, (lo, hi, step, _nl, _en) in SETTING_FIELDS.items():
            schema[vol.Required(key, default=getattr(defaults, key))] = selector.NumberSelector(
                selector.NumberSelectorConfig(min=lo, max=hi, step=step, mode=selector.NumberSelectorMode.BOX))
        plan = PlanSettings.from_dict(current)
        for key, (lo, hi, step, _nl, _en) in PLAN_FIELDS.items():
            schema[vol.Required(key, default=getattr(plan, key))] = selector.NumberSelector(
                selector.NumberSelectorConfig(min=lo, max=hi, step=step, mode=selector.NumberSelectorMode.BOX))
        for key in PLAN_TIMES:
            schema[vol.Required(key, default=getattr(plan, key))] = selector.TextSelector()
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))


# ---------------------------------------------------------------------------------------------- kamers (V4 punt 12)
def _room_schema(d: dict) -> vol.Schema:
    def ent(domain, multiple=False, device_class=None):
        cfg = selector.EntitySelectorConfig(domain=domain, multiple=multiple)
        if device_class:
            cfg = selector.EntitySelectorConfig(domain=domain, multiple=multiple, device_class=device_class)
        return selector.EntitySelector(cfg)

    def num(lo, hi, step=0.5, unit="°C"):
        return selector.NumberSelector(selector.NumberSelectorConfig(
            min=lo, max=hi, step=step, unit_of_measurement=unit, mode=selector.NumberSelectorMode.BOX))

    def opt(key, sel, sub=None):
        src = d if sub is None else d
        return {vol.Optional(key, description={"suggested_value": src.get(key)}): sel}

    text = selector.TextSelector()
    base = {
        vol.Required("name", default=d.get("name", "")): text,
        vol.Optional("sensor", description={"suggested_value": d.get("sensor")}): ent("sensor", device_class="temperature"),
        vol.Required("trv", default=d.get("trv", vol.UNDEFINED)): ent("climate"),
        vol.Required("opening", default=d.get("opening", vol.UNDEFINED)): ent("number"),
        vol.Required("closing", default=d.get("closing", vol.UNDEFINED)): ent("number"),
        vol.Required("day", default=d.get("day", 20.0)): num(10, 25),
        vol.Required("night", default=d.get("night", 18.0)): num(10, 25),
        vol.Optional("fan", description={"suggested_value": d.get("fan")}): ent("fan"),
        vol.Optional("windows", description={"suggested_value": d.get("windows")}): ent("binary_sensor", True),
        vol.Optional("radiator", description={"suggested_value": d.get("radiator")}): ent(
            "sensor", device_class="temperature"),
        vol.Optional("trv_sensor", default=bool(d.get("trv_sensor"))): selector.BooleanSelector(),
        vol.Optional("capped", default=bool(d.get("capped"))): selector.BooleanSelector(),
    }
    away = {}
    for k, sel in (("away", num(0, 5)), ("away_day", num(10, 25)), ("away_night", num(10, 25)),
                   ("price_down", num(0, 3)), ("floor", num(5, 22)), ("cold_day", num(10, 25)),
                   ("cold_night", num(10, 25)), ("cold_below", num(-20, 15))):
        away.update(opt(k, sel))
    occ = {vol.Optional("kid", default=bool(d.get("kid"))): selector.BooleanSelector(),
           vol.Optional("occ_kind", default=d.get("occ_kind", "geen")): selector.SelectSelector(
               selector.SelectSelectorConfig(options=["geen", "bed", "camera"], translation_key="occ_kind",
                                             mode=selector.SelectSelectorMode.DROPDOWN))}
    occ.update(opt("occ_entities", ent("binary_sensor", True)))
    occ.update(opt("sleep", text))
    occ.update(opt("sleep_weekend", text))
    warm = {}
    for k, sel in (("warm_temp", num(15, 25)), ("warm_temp_cold", num(15, 25)), ("warm_periods", text)):
        warm.update(opt(k, sel))
    if section is None:
        return vol.Schema({**base, **away, **occ, **warm})
    collapsed = lambda keys: not any(d.get(k) not in (None, False, "", [], "geen") for k in keys)  # noqa: E731
    return vol.Schema({**base,
                       vol.Required("afwezig"): section(vol.Schema(away), {"collapsed": collapsed(
                           ["away", "away_day", "price_down", "floor", "cold_day"])}),
                       vol.Required("bezetting"): section(vol.Schema(occ), {"collapsed": collapsed(
                           ["kid", "occ_kind", "sleep"])}),
                       vol.Required("warm"): section(vol.Schema(warm), {"collapsed": collapsed(["warm_temp"])})})


def _flatten(user_input: dict) -> dict:
    out = {}
    for k, v in user_input.items():
        if isinstance(v, dict) and k in ("afwezig", "bezetting", "warm"):
            out.update(v)
        else:
            out[k] = v
    if out.get("occ_kind") == "geen":
        out.pop("occ_kind")
        out.pop("occ_entities", None)
    return {k: v for k, v in out.items() if v not in (None, "", [])}


class RoomSubentryFlow(ConfigSubentryFlow):
    """Kamer toevoegen of bewerken: één kaart per kamer onder de DeWarmte-integratie."""

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            data = _flatten(user_input)
            from homeassistant.util import slugify
            key = "climate." + slugify(data["name"])
            taken = {s.data.get("key") for s in self._get_entry().subentries.values()}
            if key in taken:
                errors["name"] = "room_exists"
            else:
                data["key"] = key
                return self.async_create_entry(title=data["name"], data=data, unique_id=key)
        return self.async_show_form(step_id="user", data_schema=_room_schema(user_input or {}), errors=errors)

    async def async_step_reconfigure(self, user_input=None):
        sub = self._get_reconfigure_subentry()
        if user_input is not None:
            data = {**_flatten(user_input), "key": sub.data["key"]}
            return self.async_update_and_abort(self._get_entry(), sub, data=data, title=data["name"])
        return self.async_show_form(step_id="reconfigure", data_schema=_room_schema(dict(sub.data)))
