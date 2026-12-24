"""Coördinator: pollt Modbus, draait de engine, voert toegestane writes uit en maakt het uurrapport."""
from __future__ import annotations

import asyncio
import json
import math
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.components import persistent_notification
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .v4 import V4
from .occupancy import Occupancy, parse as parse_occupancy
from .arrival import Approach, Arrivals, distance_km, effective_return
from .calibration import Calibration
from .pomp_t import PtCop, effective_rank
from .degreedays import DegreeDays
from .digest import Digest, quiet
from .roomcfg import effective_cfg
from .monthly import Monthly, month_key, prev_month
from . import registers as R
from .bus import ModbusBus, ModbusError, ModbusTimeout, read_registers
from .const import (CONF_CAPPED, CONF_ROOM_CFG, CONF_COLD_EXCLUDE, CONF_DOWN_TOPIC, CONF_NOTIFY, CONF_OUTDOOR, CONF_PRESENCE, CONF_PERSONS, CONF_RETURN, CONF_PRICE_SERVICE, CONF_SCHEDULES, CONF_PRICE, CONF_PRICE_LEVEL, CONF_ROOMS, CONF_TRV_ROOMS,
                    CONF_UP_TOPIC, DOMAIN)
from .engine import Engine, Inputs, Room, Settings
from .insights import Alerts, CycleCounter, DhwLearner, DhwSettings, WeekStats
from .obslog import ObsLog
from .planner import PlanSettings, PricePlanner
from .report import HourReport
from .copstats import CopStats
from .rooms import RoomController, parse_room_config
from .writes import WriteGuard

HARD_BLOCKS = ("kritieke Modbus-data niet vers", "storing actief", "ontdooien actief")
TRV_SETPOINT_MARGIN = 4.0   # TRV-setpoint = kamerdoel + marge, zodat de TRV zelf nooit dichtknijpt
TRV_SETPOINT_MAX = 25.0
SENSOR_STALE_S = 1800      # kamersensor zo lang stil: terugvallen op de TRV-sensor

_LOGGER = logging.getLogger(__name__)
SLAVE_NAMES = {1: "SunRain (pomp AO)", 2: "Pomp T", 5: "Meter pomp AO", 7: "Meter pomp T",
               14: "Warmtemeter AO", 16: "Warmtemeter T"}


def _f(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class DeWarmteCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry,
                         update_interval=timedelta(seconds=R.FAST))
        self.entry = entry
        self.cfg = effective_cfg(entry)     # kamers uit de kamerkaarten (V4 punt 12)
        self.settings = Settings.from_dict(self.cfg)
        self.engine = Engine(self.settings)
        self.bus = ModbusBus(self._send)
        self._raw: dict[tuple[int, int], tuple[int, float]] = {}
        self._sched = {(b.slave, b.start, b.count): {"next": 0.0, "fails": 0, "err": None, "ok": None}
                       for b in R.BLOCKS}
        self._store = Store(hass, 1, f"{DOMAIN}.state")
        self._unsub = None
        self._saved: dict | None = None
        self._last_summary: str | None = None
        self._last_obs = 0.0
        self._obs = ObsLog(hass.config.path("dewarmte"))
        self.guard = WriteGuard()
        self.control_enabled = True          # standaard aan; keuze wordt bewaard
        self.trip_reason: str | None = None
        self.report = HourReport()
        self.last_report: dict = {"titel": None, "tekst": None}
        self.actions: list[dict] = []        # laatste 30 acties
        self._unsub_time = None
        self._last_values: dict = {}
        self._last_decision: dict = {}
        self.service_until = 0.0             # monotonic; servicemodus aan zolang now < service_until
        self.disinfect: dict | None = None   # actieve handmatige desinfectie
        self.vent: dict | None = None        # actief ontluchtprogramma (816 bit 4)
        self.planner = PricePlanner(PlanSettings.from_dict(self.cfg), None, self.cfg.get(CONF_SCHEDULES),
                                    self._capped_rooms())
        self.plan_enabled = True
        self.vacation_on = False             # vakantiemodus (handmatig)
        self.kids_away = False               # 'Kinderen afwezig' (alleen handmatig)
        self.occ = Occupancy(parse_occupancy(self.cfg.get(CONF_ROOM_CFG)))
        self._unsub_occ = None
        self.arrivals = Arrivals()           # geleerde thuiskomst (V4 punt 6)
        self.calib = Calibration()           # sensorkalibratie (V4 punt 8)
        self.ptcop = PtCop()                 # COP van Pomp T (V4 punt 9)
        self.gd = DegreeDays()               # kWh per graaddag (V4 punt 10)
        self.digest = Digest()               # dagoverzicht niet-urgente meldingen (V4 punt 11)
        self.monthly = Monthly()             # maandrapport (V4 punt 13)
        self.month_report: dict = {}
        self._unsub_min = None
        self.dhw_eff: dict = {}
        self.dhw_eff_hours: list[float] = []
        self.calib_msg = ""
        self.approach = Approach()           # afstand tot huis per persoon
        self._persons: list[str] = []
        self._unsub_pers = None
        self._unsub_away = None
        self._unsub_fan = None
        self._fan_ramp_ok: dict[str, bool] = {}
        self._ret: dict | None = None        # verwachte thuiskomst: {"t","lead","why","bron"}
        self._lead_cache: tuple[float, float, float] | None = None
        self.vacation_return: float | None = None   # epoch terugkomst; None = tot handmatig uit
        self._last_plan = 0.0
        self._last_price_fetch = 0.0
        self._price_error: str | None = None
        self.plan_rooms: dict[str, dict] = {}
        self._plan_info: dict | None = None
        self._plan_info_t = 0.0
        self._auto_dis_t = 0.0
        self.alerts = Alerts()
        self.cycles = CycleCounter()
        self.dhw = DhwLearner(DhwSettings(usage_temp=self.settings.dhw_usage_temp or 50.0))
        self.week = WeekStats()
        self.last_week: dict = {"titel": None, "tekst": None}
        self.last_alerts: list[dict] = []
        self._unsub_week = None
        self._saved_t = 0.0
        self.room_cfgs = parse_room_config(self.cfg.get(CONF_ROOM_CFG))
        self.trv_rooms: set[str] = set(self.cfg.get(CONF_TRV_ROOMS) or [])
        self.rooms_ctl = RoomController(self.room_cfgs, no_window=self.trv_rooms)
        self.room_control = False            # zelflerende kamerregeling (vervangt VTherm) aan/uit
        self.room_info: dict[str, dict] = {}
        self._room_inputs: dict[str, Room] = {}
        self._last_room = 0.0
        self._supply_ema: float | None = None
        self._supply_t: float | None = None
        self._supply_weight = 0.0
        self.supply_info: dict = {}
        self._trv_set: dict[str, float] = {}
        self._cold_rooms: set[str] = set()        # kamers met het koud-weer-doel (koud=…@…)
        self._room_offset: dict[str, float] = {}   # werkelijke prijs-offset per kamer (na begrenzing)
        self._room_task = None
        self.cop = CopStats()
        self.v4 = V4(self)

    # ------------------------------------------------------------ levenscyclus
    async def async_setup(self) -> None:
        stored = await self._store.async_load() or {}
        self.engine = Engine(self.settings, stored)
        self.control_enabled = bool(stored.get("control_enabled", True))
        self.plan_enabled = bool(stored.get("plan_enabled", True))
        self.vacation_on = bool(stored.get("vacation_on", False))
        self.kids_away = bool(stored.get("kids_away", False))
        self.occ = Occupancy(parse_occupancy(self.cfg.get(CONF_ROOM_CFG)), stored.get("occ"),
                             lead_h=float(self.cfg.get("occupancy_lead_h", 1.5)))
        occ_ents = [e for c in self.occ.cfgs.values() for e in c.entities]
        if occ_ents:
            self._unsub_occ = async_track_state_change_event(self.hass, occ_ents, self._on_occ)
            self._occ_refresh(time.time())
        self.arrivals = Arrivals(stored.get("arrivals"))
        self.calib = Calibration(stored.get("calib"))
        self.ptcop = PtCop(stored.get("ptcop"))
        self.gd = DegreeDays(stored.get("gd"))
        self.digest = Digest(stored.get("digest"))
        self.monthly = Monthly(stored.get("monthly"))
        if self.monthly.reports:
            self.month_report = self.monthly.reports[sorted(self.monthly.reports)[-1]]
        self._persons = sorted(self.cfg.get(CONF_PERSONS) or self.hass.states.async_entity_ids("person"))
        if self._persons and self.cfg.get("arrival_learn", True):
            self._unsub_pers = async_track_state_change_event(self.hass, self._persons, self._on_person)
            self._person_update(time.time())
            self._unsub_away = self.hass.bus.async_listen("dewarmte_weg", self._on_away_event)
        self.vacation_return = stored.get("vacation_return")
        self.planner = PricePlanner(PlanSettings.from_dict(self.cfg), stored.get("planner"), self.cfg.get(CONF_SCHEDULES),
                                    self._capped_rooms())
        self.cycles = CycleCounter(stored.get("cycles"))
        self.dhw = DhwLearner(DhwSettings(usage_temp=self.settings.dhw_usage_temp or 50.0), stored.get("dhw"))
        self.week = WeekStats(stored.get("week"))
        self.last_week = stored.get("last_week") or self.last_week
        self.rooms_ctl = RoomController(self.room_cfgs, stored.get("rooms"), no_window=self.trv_rooms)
        self.cop = CopStats(stored.get("cop"))
        self.room_control = bool(stored.get("room_control", False)) and bool(self.room_cfgs)
        self.v4 = V4(self)
        await self.v4.async_setup()
        self._unsub = await mqtt.async_subscribe(
            self.hass, self.cfg[CONF_UP_TOPIC], self._on_message, 0, encoding=None)
        self._unsub_time = async_track_time_change(self.hass, self._on_hour, minute=0, second=15)
        self._unsub_week = async_track_time_change(self.hass, self._on_week, hour=19, minute=0, second=30)
        self._unsub_min = async_track_time_change(self.hass, self._on_minute, second=40)
        self._unsub_fan = async_track_time_change(self.hass, self._on_fan_tick, second=[1, 13, 25, 37, 49])
        start_bg = getattr(self.hass, "async_create_background_task", None)
        if start_bg:
            start_bg(self.async_cleanup_old_discovery(), "dewarmte_mqtt_opruimen")

    async def async_cleanup_old_discovery(self, wait: float = 15.0) -> int:
        """Wist achtergebleven (retained) MQTT-discovery van de oude DeWarmte-app.

        Alleen berichten met unique_id 'dewarmte_…' én een availability_topic onder 'dewarmte/' worden
        gewist, plus de bijbehorende state-topics. Andere MQTT-apparaten blijven onaangeroerd.
        """
        found: set[str] = set()

        @callback
        def _msg(msg) -> None:
            if not getattr(msg, "retain", False) or not msg.payload:
                return
            try:
                data = json.loads(msg.payload)
            except (TypeError, ValueError):
                return
            if (isinstance(data, dict) and str(data.get("unique_id", "")).startswith("dewarmte_")
                    and str(data.get("availability_topic", "")).startswith("dewarmte/")):
                found.add(msg.topic)
                for key in ("state_topic", "command_topic", "availability_topic"):
                    if str(data.get(key, "")).startswith("dewarmte/"):
                        found.add(data[key])

        try:
            unsub = await mqtt.async_subscribe(self.hass, "homeassistant/#", _msg, 0)
        except Exception as err:  # noqa: BLE001 - opruimen is optioneel
            _LOGGER.debug("Opruimen oude MQTT-discovery overgeslagen: %s", err)
            return 0
        await asyncio.sleep(wait)
        unsub()
        for topic in sorted(found):
            await mqtt.async_publish(self.hass, topic, "", qos=0, retain=True)
        if found:
            _LOGGER.warning("Oude MQTT-discovery van de DeWarmte-app gewist: %d topics", len(found))
        return len(found)

    async def async_shutdown(self) -> None:
        for unsub in (self._unsub, self._unsub_time, self._unsub_week, self._unsub_occ, self._unsub_pers, self._unsub_min,
                      self._unsub_away, self._unsub_fan):
            if unsub:
                try:
                    unsub()
                except ValueError:          # al afgemeld (afsluiten wordt soms twee keer aangeroepen)
                    pass
        self._unsub = self._unsub_time = self._unsub_week = self._unsub_occ = self._unsub_pers = self._unsub_min = None
        self._unsub_away = self._unsub_fan = None
        await self._store.async_save(self._state())
        await self.v4._store.async_save(self.v4._export())
        await super().async_shutdown()

    @callback
    def _on_message(self, msg) -> None:
        payload = msg.payload
        self.bus.feed(payload.encode("latin-1") if isinstance(payload, str) else bytes(payload))

    async def _send(self, frame: bytes) -> None:
        await mqtt.async_publish(self.hass, self.cfg[CONF_DOWN_TOPIC], frame, qos=0, retain=False)

    def _state(self) -> dict:
        return {**self.engine.export_state(), "control_enabled": self.control_enabled,
                "plan_enabled": self.plan_enabled, "planner": self.planner.export_state(),
                "vacation_on": self.vacation_on, "vacation_return": self.vacation_return, "kids_away": self.kids_away,
                "occ": self.occ.export(), "arrivals": self.arrivals.export(), "calib": self.calib.export(), "ptcop": self.ptcop.export(), "gd": self.gd.export(), "digest": self.digest.export(), "monthly": self.monthly.export(),
                "cycles": self.cycles.export_state(), "dhw": self.dhw.export_state(),
                "week": self.week.export_state(), "last_week": self.last_week,
                "rooms": self.rooms_ctl.export_state(), "room_control": self.room_control,
                "cop": self.cop.export()}

    async def async_set_control(self, enabled: bool, reason: str | None = None) -> None:
        was = self.control_enabled
        self.control_enabled = enabled
        self.trip_reason = None if enabled else reason
        if enabled:
            self.guard.failures = 0
            for rs in self.rooms_ctl.state.values():
                rs.u = None                                    # kleppen opnieuw overnemen
        elif was and self.room_control:
            await self._hand_back()                            # TRV's niet op een vaste stand laten staan
        await self._store.async_save(self._state())
        _LOGGER.warning("Regeling %s%s", "AAN" if enabled else "UIT", f": {reason}" if reason else "")
        self.async_update_listeners()

    # ------------------------------------------------------------ schrijven
    def _refresh(self, slave: int, reg: int) -> None:
        """Het blok waar dit register in zit bij de volgende poll direct opnieuw lezen."""
        for (sl, start, count), st in self._sched.items():
            if sl == slave and start <= reg < start + count:
                st["next"] = 0.0

    def _log_action(self, item: dict) -> None:
        self.report.action(item)
        self.actions = (self.actions + [item])[-30:]

    async def _execute(self, decision: dict) -> None:
        hard = [b for b in decision["blocks"] if b in HARD_BLOCKS]
        if not self.control_enabled or hard:
            return
        now = time.monotonic()
        for p in decision["planned_writes"]:
            if self.disinfect and (p["slave"], p["register"]) == (2, 6):
                continue                                                   # desinfectie heeft voorrang
            if self.vent and p["slave"] == 1:
                continue                                                   # ontluchten: pomp AO met rust laten
            slave, reg, value = p["slave"], p["register"], int(p["value"])
            why = self.guard.check(slave, reg, value, now)
            if why:
                self.report.refuse(p["name"], why)
                continue
            item = {"time": time.strftime("%H:%M"), "name": p["name"], "register": f"{slave}/{reg}",
                    "old": self._txt(p, p["current"]), "new": p["value_text"], "why": p.get("note") or self._why(p, decision),
                    "ok": False, "error": None}
            try:
                await self.bus.write_single(slave, reg, value)
                item["ok"] = True
                self._raw[(slave, reg)] = (value, time.monotonic())       # echo bevestigd
                self._refresh(slave, reg)
            except ModbusError as err:
                item["error"] = str(err)
            self.guard.record(slave, reg, now, item["ok"], value)
            self._log_action(item)
            _LOGGER.info("Schrijfactie %s %s → %s: %s", item["name"], item["old"], item["new"],
                         "OK" if item["ok"] else item["error"])
            if self.guard.tripped:
                await self.async_set_control(False, f"{self.guard.failures} schrijfacties achter elkaar mislukt")
                persistent_notification.async_create(
                    self.hass, f"De regeling is uitgeschakeld: schrijven mislukt ({item['error']}). "
                    "Controleer de DR164/RS485 en zet de schakelaar 'Regeling actief' weer aan.",
                    title="DeWarmte: regeling gestopt", notification_id="dewarmte_storing")
                await self._notify("DeWarmte: regeling gestopt", f"Schrijven mislukt: {item['error']}")
                return

    @staticmethod
    def _txt(p: dict, cur) -> str:
        if cur is None:
            return "?"
        if p["register"] == 773:
            return "aan" if cur else "uit"
        if p["register"] == 775:
            return {0: "Normaal", 1: "Boost", 2: "Stil"}.get(int(cur), str(cur))
        return f"{int(cur)} °C"

    @staticmethod
    def _why(p: dict, d: dict) -> str:
        if p["register"] == 775:
            return d.get("power_mode_reason", "")
        if p["register"] == 773:
            if p["value"]:
                if d.get("v4_steer") and not d.get("source_support"):
                    return "V4-plan: stoken dit uur (bufferen/opwarmen volgens plan)"
                return "bronondersteuning Pomp T" if d.get("source_support") else (
                    "warmtevraag" if d.get("heat_demand") else "basislast")
            return "V4-plan: dit uur niet stoken" if d.get("v4_steer") else "geen warmtevraag"
        if p["register"] == 769:
            if d.get("run_keep"):
                return f"minimale looptijd volmaken: {d.get('supply_target')} °C"
            if d.get("source_hold"):
                return "bron voor Pomp T: tapwaterbeurt afmaken"
            if d.get("v4_steer") and not d.get("source_support"):
                return f"V4-plan: aanvoer {d.get('supply_target')} °C dit uur"
            src = ("warmtevraag" if d.get("heat_demand") else "basislast" if d.get("base_load")
                   else "bronondersteuning" if d.get("source_support") else "uitdraaien zonder vraag")
            return (f"{src}: stooklijn {d.get('base_curve')} + preset {d.get('feedforward')} + klep {d.get('trim')}"
                    f" + offset {d.get('offset')} ({d.get('trim_reason')})")
        return ""

    # ------------------------------------------------------------ directe writes (service, desinfectie)
    async def _write_now(self, slave: int, reg: int, value: int, name: str, old, new: str, why: str,
                         service: bool = False) -> dict:
        item = {"time": time.strftime("%H:%M"), "name": name, "register": f"{slave}/{reg}", "old": old,
                "new": new, "why": why, "ok": False, "error": None}
        try:
            await self.bus.write_single(slave, reg, value, service=service)
            item["ok"] = True
            self._raw[(slave, reg)] = (value & 0xFFFF, time.monotonic())
            self._refresh(slave, reg)
        except ModbusError as err:
            item["error"] = str(err)
        if not service:
            self.guard.record(slave, reg, time.monotonic(), item["ok"], value)
        self._log_action(item)
        _LOGGER.info("%s %s: %s → %s: %s", "Service" if service else "Schrijfactie", name, old, new,
                     "OK" if item["ok"] else item["error"])
        return item

    # ------------------------------------------------------------ servicemodus
    @property
    def service_mode(self) -> bool:
        return time.monotonic() < self.service_until

    def set_service_mode(self, on: bool) -> None:
        self.service_until = time.monotonic() + 1800 if on else 0.0
        _LOGGER.warning("Servicemodus %s", "AAN (30 min)" if on else "UIT")
        self.async_update_listeners()

    async def async_service_write(self, slave: int, reg: int, value: int, name: str) -> None:
        from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415
        if not self.service_mode:
            raise HomeAssistantError("Zet eerst de schakelaar 'Servicemodus' aan.")
        if not self._status().get(slave, {}).get("ok"):
            raise HomeAssistantError(f"Geen verse Modbus-data van slave {slave}; wijziging niet verstuurd.")
        old = self._raw.get((slave, reg), (None,))[0]
        if old is not None and old >= 0x8000 and value < 0:
            old -= 0x10000
        item = await self._write_now(slave, reg, value, f"[service] {name}", old, str(value), "handmatig", service=True)
        self.service_until = max(self.service_until, time.monotonic() + 600)   # na een wijziging nog ≥ 10 min open
        await self.hass.async_add_executor_job(self._obs.service_log, {**item, "datum": time.strftime("%Y-%m-%d")})
        self.async_update_listeners()
        if not item["ok"]:
            raise HomeAssistantError(f"Schrijven mislukt: {item['error']}")

    # ------------------------------------------------------------ watersysteem ontluchten (816 bit 4)
    VENT_MASK = 1 << 4
    VENT_MAX_MIN = 30

    async def _vent_write(self, on: bool, why: str) -> dict:
        item = {"time": time.strftime("%H:%M"), "name": "watersysteem ontluchten " + ("start" if on else "stop"),
                "register": "1/816 bit 4", "old": "?", "new": "aan" if on else "uit", "why": why,
                "ok": False, "error": None}
        try:
            old, new = await self.bus.write_bits(1, 816, self.VENT_MASK, on)
            item.update(ok=True, old=f"{old:#06x}", new=f"{new:#06x}")
            self._raw[(1, 816)] = (new, time.monotonic())
            self._refresh(1, 816)
        except ModbusError as err:
            item["error"] = str(err)
        self._log_action(item)
        _LOGGER.warning("Ontluchten %s: %s", "start" if on else "stop", "OK" if item["ok"] else item["error"])
        return item

    async def async_start_vent(self) -> None:
        from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415
        if self.vent:
            return
        if not self.service_mode:
            raise HomeAssistantError("Zet eerst de schakelaar 'Servicemodus' aan.")
        if not self._status().get(1, {}).get("ok"):
            raise HomeAssistantError("Geen verse Modbus-data van de SunRain; ontluchten niet gestart.")
        item = await self._vent_write(True, f"handmatig (max {self.VENT_MAX_MIN} min)")
        if not item["ok"]:
            raise HomeAssistantError(f"Ontluchten starten mislukt: {item['error']}")
        self.vent = {"start": time.monotonic(), "started": time.strftime("%H:%M"), "seen": False}
        await self._notify_both("DeWarmte: ontluchten gestart",
                                f"Watersysteem ontluchten gestart (816 bit 4, {item['old']} → {item['new']}). "
                                f"De regeling laat pomp AO zolang met rust; uiterlijk na {self.VENT_MAX_MIN} min stopt het.")
        self.async_update_listeners()

    async def async_stop_vent(self, reason: str = "handmatig gestopt") -> None:
        v, self.vent = self.vent, None
        item = await self._vent_write(False, reason)
        if v or not item["ok"]:
            await self._notify_both("DeWarmte: ontluchten " + ("gestopt" if item["ok"] else "stoppen mislukt"),
                                    reason if item["ok"] else f"{reason}; fout: {item['error']}")
        self.async_update_listeners()

    async def _vent_step(self) -> None:
        v = self.vent
        if not v:
            return
        self._refresh(1, 816)
        raw = self._raw.get((1, 816))
        bit = None if raw is None or raw[1] < v["start"] else bool(raw[0] & self.VENT_MASK)
        age = time.monotonic() - v["start"]
        if bit:
            v["seen"] = True
        if v["seen"] and bit is False:
            self.vent = None
            await self._notify_both("DeWarmte: ontluchten klaar",
                                    f"De SunRain heeft het ontluchten na {age / 60:.0f} min zelf beëindigd.")
            self.async_update_listeners()
        elif not v["seen"] and age > 120:
            await self.async_stop_vent("bit 4 niet bevestigd door de SunRain binnen 2 min")
        elif age > self.VENT_MAX_MIN * 60:
            await self.async_stop_vent(f"maximale duur {self.VENT_MAX_MIN} min bereikt")

    def vent_text(self) -> str:
        v = self.vent
        if not v:
            return "uit"
        return f"bezig sinds {v['started']}" + ("" if v["seen"] else " (wacht op bevestiging)")

    # ------------------------------------------------------------ handmatige desinfectie
    async def _auto_disinfection(self, decision: dict) -> None:
        """Na X dagen zonder ≥ 60 °C: desinfectie op het goedkoopste moment (uiterlijk een dag later)."""
        days, limit = decision.get("legionella_days"), self.settings.legionella_auto_days
        if (not limit or days is None or days < limit or self.disinfect or not self.control_enabled
                or time.time() - self._auto_dis_t < 86400):
            return
        price = self.planner.price_now(time.time())
        lim = self._block_limit(time.time())
        if price is not None and lim is not None and price >= lim:
            return                                       # niet bij dure stroom
        if self.settings.dhw_ride and self.engine.season and days < limit + 1 and not self.engine.running:
            return                                       # wacht op een stookbeurt, uiterlijk een dag later toch
        rank = self.planner.rank_now(time.time())
        if (rank is not None and rank <= 0.1) or days >= limit + 1 or (rank is None and days >= limit):
            self._auto_dis_t = time.time()
            await self.async_start_disinfection(f"automatisch: {days:.1f} dagen niet ≥ 60 °C"
                                                + ("" if rank is None else f", prijsrang {rank:.0%}"))

    async def async_start_disinfection(self, reason: str = "handmatig") -> None:
        if self.disinfect:
            return
        v = self._last_values.get("raw", {})
        target = int(min(70, max(60, v.get("r2_10") or 60)))
        hold = int(min(90, max(10, v.get("r2_11") or 30)))
        prev = self._last_values.get("pt_set")
        item = await self._write_now(2, 6, target, "desinfectie gestart", "?" if prev is None else f"{int(prev)} °C",
                                     f"{target} °C", f"{reason}; vasthouden {hold} min, alleen warmtepomp")
        if not item["ok"]:
            await self._notify_both("DeWarmte: desinfectie niet gestart", f"Schrijven mislukt: {item['error']}")
            return
        self.week.disinfections += 1
        self.disinfect = {"phase": "opwarmen", "target": target, "hold": hold, "start": time.monotonic(),
                          "reached": None, "max_top": None, "started": time.strftime("%H:%M")}
        grid = v.get("r2_25")
        warn = f" Let op: 'Set temperature when powered by grid' (reg 25) staat op {int(grid)} °C." if grid and grid < target else ""
        await self._notify_both("DeWarmte: desinfectie gestart",
                                f"{reason.capitalize()}. Pomp T warmt op tot {target} °C en houdt dat {hold} min vast (zonder element).{warn}")
        self.async_update_listeners()

    async def async_stop_disinfection(self, reason: str = "handmatig gestopt", ok: bool = False) -> None:
        dis, self.disinfect = self.disinfect, None
        if not dis:
            return
        back = self._last_decision.get("dhw_setpoint_advice") or 45
        await self._write_now(2, 6, int(back), "desinfectie klaar" if ok else "desinfectie gestopt",
                              f"{dis['target']} °C", f"{int(back)} °C", reason)
        top = dis["max_top"]
        await self._notify_both("DeWarmte: desinfectie " + ("geslaagd" if ok else "gestopt"),
                                f"{reason}. Hoogste temperatuur boven in de boiler: "
                                f"{'–' if top is None else f'{top:.0f} °C'}. Setpoint terug naar {int(back)} °C.")
        self.async_update_listeners()

    async def _disinfect_step(self, v: dict) -> None:
        d = self.disinfect
        if not d:
            return
        now, top = time.monotonic(), v.get("dhw_top")
        if top is not None:
            d["max_top"] = top if d["max_top"] is None else max(d["max_top"], top)
        if d["phase"] == "opwarmen" and top is not None and top >= d["target"] - 1:
            d["phase"], d["reached"] = "vasthouden", now
        if d["phase"] == "vasthouden" and now - d["reached"] >= d["hold"] * 60:
            await self.async_stop_disinfection(f"{d['target']} °C {d['hold']} min vastgehouden", ok=True)
        elif d["phase"] == "opwarmen" and now - d["start"] > 4 * 3600:
            await self.async_stop_disinfection(f"{d['target']} °C niet gehaald binnen 4 uur")

    def disinfect_text(self) -> str:
        d = self.disinfect
        if not d:
            return "uit"
        if d["phase"] == "vasthouden":
            left = max(0, d["hold"] - (time.monotonic() - d["reached"]) / 60)
            return f"vasthouden {d['target']} °C, nog {left:.0f} min"
        return f"opwarmen naar {d['target']} °C (gestart {d['started']})"

    async def _notify_both(self, title: str, message: str) -> None:
        persistent_notification.async_create(self.hass, message, title=title, notification_id="dewarmte_desinfectie")
        await self._notify(title, message)

    # ------------------------------------------------------------ uurrapport
    async def _notify(self, title: str, message: str, urgent: bool = False) -> None:
        svc = (self.cfg.get(CONF_NOTIFY) or "").strip().removeprefix("notify.")
        if not svc:
            return
        payload: dict = {"title": title, "message": message}
        if urgent and svc.startswith("mobile_app"):
            payload["data"] = {"push": {"interruption-level": "time-sensitive"}}
        try:
            await self.hass.services.async_call("notify", svc, payload, blocking=False)
        except Exception as err:  # noqa: BLE001 - een melding mag de regeling nooit stoppen
            _LOGGER.warning("Melding via notify.%s mislukt: %s", svc, err)

    async def _on_minute(self, _now=None) -> None:
        now = time.time()
        if self.room_control:
            self.monthly.feed_rooms(now, self.room_info)
        if self.digest.due(now, self.planner.s.report_time):
            await self.async_send_daily()
        if self.monthly.due(now, self.planner.s.report_time):
            await self.async_send_monthly()

    async def async_send_monthly(self, current: bool = False) -> None:
        """Maandrapport over de vorige maand (op de 1e), of de tussenstand van de lopende maand (knop)."""
        now = time.time()
        month = month_key(now) if current else prev_month(month_key(now))

        def cop_for(src):
            a = self.cop.attrs(src, "month") or {}
            if a.get("periode") == month:
                return a
            prev = a.get("vorige_periode") or {}
            return prev if prev.get("periode") == month else None
        rep = self.monthly.build(month, self.gd.days, cop_for("ao"), cop_for("pt"), self.v4.energy)
        title, text = self.monthly.text(rep)
        if current:
            title += " (tussenstand)"
        self.month_report = {**rep, "titel": title, "tekst": text}
        persistent_notification.async_create(self.hass, text, title=title, notification_id="dewarmte_maandrapport")
        await self._notify(title, text)
        if not current:
            self.monthly.last_sent = month_key(now)
        await self._store.async_save(self._state())
        self.async_update_listeners()

    async def async_send_daily(self) -> None:
        """Dagelijks overzicht op de telefoon (V4 punt 11)."""
        now = time.time()
        yday = time.strftime("%Y-%m-%d", time.localtime(now - 86400))
        lines = []
        d = self.gd.days.get(yday)
        if d:
            r = d["kwh"] / d["gd"] if d["gd"] >= 1 else None
            lines.append(f"Gisteren: {d['kwh']:.1f} kWh verwarming bij {d['gd']:.1f} graaddagen"
                         + (f" ({r:.2f} kWh/graaddag)" if r else "") + f", buiten gem. {d['to']:.1f} °C")
        r4 = self.gd.state(now)
        if r4 is not None:
            lines.append(f"Laatste 4 weken: {r4:.2f} kWh per graaddag")
        top = _f(self._last_values.get("dhw_top"))
        if top is not None:
            lines.append(f"Tapwater nu {top:.0f} °C")
        title, text = self.digest.build(now, lines)
        persistent_notification.async_create(self.hass, text, title=title, notification_id="dewarmte_dagoverzicht")
        await self._notify(title, text)
        self.digest.sent(now)
        await self._store.async_save(self._state())

    async def _on_hour(self, _now=None) -> None:
        await self.async_send_report()

    # ------------------------------------------------------------ weekrapport
    def _energies(self, v: dict | None = None) -> dict:
        v = self._last_values if v is None else v
        return {k: v.get(k) for k in ("ao_pm_energy", "ao_hm_energy", "pt_pm_energy")}

    async def _on_week(self, _now=None) -> None:
        if time.localtime().tm_wday == 6:          # zondag
            await self.async_send_week_report(reset=True)

    async def async_send_week_report(self, reset: bool = False) -> None:
        wall = time.time()
        title, text, data = self.week.build(wall, self._energies(), self.cycles, self.dhw,
                                            self.dhw.s.usage_temp, self._last_decision.get("legionella_days"))
        if not reset:
            title += " (tussenstand)"
        self.last_week = {"titel": title, "tekst": text, **data}
        persistent_notification.async_create(self.hass, text, title=title, notification_id="dewarmte_weekrapport")
        await self._notify(title, text)
        if reset:
            self.week.reset(wall, self._energies())
        await self._store.async_save(self._state())
        self.async_update_listeners()

    # ------------------------------------------------------------ meldingen en leren
    def _room_rows(self) -> list[dict]:
        rows = []
        for ent in self.cfg.get(CONF_ROOMS, []):
            if self.room_control and ent in self.room_info:
                i = self.room_info[ent]
                if i.get("current") is not None:
                    rows.append({"id": ent, "name": i["name"], "current": i["current"], "target": i.get("target"),
                                 "heating": i.get("mode") == "heat" and not i.get("window")})
                continue
            st = self.hass.states.get(ent)
            if st is None or st.state in ("unavailable", "unknown"):
                continue
            a = st.attributes
            window = str(a.get("window_state", "off")).lower() == "on"
            rows.append({"id": ent, "name": a.get("friendly_name", ent), "current": _f(a.get("current_temperature")),
                         "target": _f(a.get("temperature")), "heating": st.state == "heat" and not window})
        return rows

    def _capped_rooms(self) -> list[str]:
        """Kamers met absoluut maximum; niet ingesteld = alle kamers met 'slaapkamer' in de naam."""
        capped = self.cfg.get(CONF_CAPPED)
        if capped is None:
            capped = [e for e in self.cfg.get(CONF_ROOMS, []) if "slaapkamer" in e]
        return list(capped)

    async def _insights_step(self, v: dict, decision: dict, status: dict) -> None:
        wall = time.time()
        self.cycles.update(v.get("compressor_running"), wall, bool(v.get("defrost")))
        heating_t = v.get("pt_pm_w") is not None and v["pt_pm_w"] >= 100
        if self.dhw.observe(wall, v.get("dhw_top"), v.get("dhw_bottom"), heating_t):
            self.week.draw(wall, self.dhw.events[-1][1])
        rows = self._room_rows()
        excl = self.cfg.get(CONF_COLD_EXCLUDE)
        if excl is None:
            excl = [e for e in self.cfg.get(CONF_ROOMS, []) if "toilet" in e]
        pt_err = {k: v.get(k) for k in ("pt_err1", "pt_err2", "pt_err3")}
        pt_fault = None if all(x is None for x in pt_err.values()) else any(x for x in pt_err.values())
        ao_code = f"code {v.get('fault_code')}/{v.get('subfault_code')}"
        pt_code = ", ".join(f"{k[-1]}: {int(x)}" for k, x in pt_err.items() if x)
        events = self.alerts.update(time.monotonic(), bool(status.get(1, {}).get("ok")), v.get("fault_active"),
                                    ao_code, pt_fault, pt_code or "–", [r for r in rows if r["id"] not in excl],
                                    {"AO": v.get("ao_hm_error") if (v.get("f_comp") or 0) > 0 else 0,
                                     "T": v.get("pt_hm_error") if (v.get("pt_pm_w") or 0) >= 100 else 0})
                                    # warmtemeter zonder flow (pomp stil) geeft altijd een foutcode: dan niet melden
        frost = {"aanvoer": _f(v.get("t_supply")), "retour": _f(v.get("t_return"))}
        frost.update({i["name"]: i.get("current") for i in self.room_info.values()})
        events = list(events) + self.alerts.frost(time.monotonic(), frost)
        for kind, text, key in events:
            title = "DeWarmte: hersteld" if kind == "hersteld" else "DeWarmte: let op"
            self.last_alerts = (self.last_alerts + [{"tijd": time.strftime("%d-%m %H:%M"), "soort": kind,
                                                     "tekst": text}])[-20:]
            if kind == "melding":
                self.week.alerts += 1
            _LOGGER.warning("%s: %s", title, text)
            persistent_notification.async_create(self.hass, text, title=title, notification_id="dewarmte_melding")
            # V4 punt 11: storing, huis koelt af en vorst meteen (ook 's nachts); de rest in het dagoverzicht
            urgent = key in ("modbus", "fault_ao", "fault_pt", "frost") or key.startswith("cold:")
            if urgent and (kind == "melding" or not quiet(wall)):
                await self._notify(title, text, urgent=kind == "melding")
            else:
                self.digest.add(wall, text if kind == "melding" else "Hersteld: " + text)
        el = None
        if v.get("ao_pm_w") is not None or v.get("pt_pm_w") is not None:
            el = (v.get("ao_pm_w") or 0) + (v.get("pt_pm_w") or 0)
        price = self.planner.price_now(wall)
        if price is None and self.cfg.get(CONF_PRICE):
            st = self.hass.states.get(self.cfg[CONF_PRICE])
            price = _f(st.state) if st is not None else None
        self.week.sample(wall, rows, el, price, self._energies(v))

    def _dhw_need(self, v: dict) -> tuple[float | None, str]:
        if not self.settings.dhw_usage_temp or self.disinfect or not self.control_enabled:
            return None, ""
        mean = self.planner._mean if self.planner.prices else None   # noqa: SLF001
        return self.dhw.need(time.time(), v.get("dhw_top"), v.get("pt_restart_diff"), self.settings.dhw_max, mean)

    def dhw_info(self) -> dict:
        wall = time.time()
        nxt = self.dhw.next_usage(wall)
        return {"volgend_tapmoment": None if nxt is None else time.strftime("%a %H:%M", time.localtime(nxt)),
                "geleerd": self.dhw.windows(wall), "tapmomenten_28d": len(self.dhw.events),
                "opwarmsnelheid_k_per_uur": round(self.dhw.rate, 1), "minimaal": self.dhw.s.usage_temp,
                "voorbereiding": self.dhw.prep,
                "laatste": [time.strftime("%a %d-%m %H:%M", time.localtime(t)) + f" ({top:.0f} °C)"
                            for t, top in self.dhw.events[-8:]][::-1]}

    async def async_send_report(self, force: bool = False) -> None:
        """Uurrapport. Telefoon alleen bij problemen, of altijd met force (knop)."""
        title, text, data = self.report.build(self._last_values, self._last_decision, self.control_enabled,
                                              self.guard.counts(time.monotonic()))
        starts = self.cycles.last_hour(time.time())
        text += f"\nCompressorstarts laatste uur: {starts} | tapwater: {self.dhw.reason}"
        trv_down = [i["name"] for i in self.room_info.values() if self.room_control and i.get("trv_ok") is False]
        vac = self.vacation_active(time.time())
        dhw_min = self.settings.vacation_dhw if vac else self.settings.dhw_floor
        problems = self.report.problems(self._last_values, self.control_enabled, starts, trv_down, dhw_min)
        now_ = time.time()
        for cfg in self.room_cfgs:
            if self.room_control and cfg is self.room_cfgs[0]:
                gd_p = self.gd.problem(now_)
                if gd_p:
                    problems.append(gd_p)
                problems.extend(self.v4.leak_problems())
            if self.room_control:
                rs_ = self.rooms_ctl.state[cfg.key]
                problems.extend(self.calib.problems(cfg.key, cfg.name, now_, bool(rs_.u)))
            since = self.rooms_ctl.state[cfg.key].fan_down_since if cfg.fan else None
            if self.room_control and since is not None and now_ - since >= 1800:
                problems.append(f"Fans {cfg.name} onbereikbaar sinds "
                                f"{time.strftime('%d-%m %H:%M', time.localtime(since))} (regeling rekent zonder fans)")
        if problems:
            text = "Problemen:\n" + "\n".join(f"  ⚠️ {p_}" for p_ in problems) + "\n\n" + text
        self.last_report = {"titel": title, "tekst": text, "problemen": problems, **data}
        persistent_notification.async_create(self.hass, text, title=title, notification_id="dewarmte_uurrapport")
        if force:
            await self._notify(title, text)
        else:
            # V4 punt 11: niet elk uur naar de telefoon, maar verzamelen voor het dagoverzicht
            for p_ in problems:
                if not p_.startswith("Regeling staat UIT"):
                    self.digest.add(now_, p_)
        self.report.reset(self._last_values)
        self.async_update_listeners()

    # ------------------------------------------------------------ polling
    async def _poll(self) -> None:
        start = time.monotonic()
        dead: set[int] = set()
        for block in sorted(R.BLOCKS, key=lambda b: b.tier):
            st = self._sched[(block.slave, block.start, block.count)]
            now = time.monotonic()
            if block.slave in dead:
                continue
            if block.tier != R.FAST and (now < st["next"] or now - start > 8.0):
                continue
            try:
                out, failed = await read_registers(self.bus, block.slave, block.start, block.count)
            except ModbusError as err:
                st["fails"] += 1
                st["err"] = str(err)
                st["next"] = now + min(1800.0, block.tier * 2 ** min(st["fails"], 8))
                if isinstance(err, ModbusTimeout):
                    dead.add(block.slave)
                if st["fails"] in (1, 10, 100):
                    _LOGGER.warning("Modbus-fout %s (%s): %s", block.label, block.slave, err)
                continue
            ts = time.monotonic()
            for addr, value in out.items():
                self._raw[(block.slave, addr)] = (value, ts)
            st.update(fails=0, err=None, ok=ts if out else st["ok"], next=ts + block.tier)
            if failed and st.get("failed") != failed:
                _LOGGER.debug("%s: registers zonder antwoord %s", block.label, failed)
            st["failed"] = failed

    def _status(self) -> dict[int, dict]:
        now = time.monotonic()
        out: dict[int, dict] = {}
        for slave in sorted({b.slave for b in R.BLOCKS}):
            blocks = [b for b in R.BLOCKS if b.slave == slave]
            tier = min(b.tier for b in blocks)
            fast = [b for b in blocks if b.tier == tier]
            scheds = [self._sched[(b.slave, b.start, b.count)] for b in fast]
            ages = [None if s["ok"] is None else now - s["ok"] for s in scheds]
            ok = all(a is not None and a <= R.max_age(tier) for a in ages)
            out[slave] = {"name": SLAVE_NAMES.get(slave, str(slave)), "ok": ok,
                          "age_s": None if any(a is None for a in ages) else round(max(ages)),
                          "error": next((s["err"] for s in scheds if s["err"]), None)}
        return out

    # ------------------------------------------------------------ invoer voor de engine
    def _room(self, entity_id: str) -> Room:
        if self.room_control and entity_id in self.rooms_ctl.rooms:
            return self._room_inputs.get(entity_id) or Room(entity_id, available=False)
        st = self.hass.states.get(entity_id)
        if st is None or st.state in ("unavailable", "unknown"):
            return Room(entity_id, available=False)
        a = st.attributes
        valve = _f(a.get("valve_open_percent"))
        if valve is None and isinstance(a.get("vtherm_over_climate_valve"), dict):
            valve = _f(a["vtherm_over_climate_valve"].get("valve_open_percent"))
        return Room(entity_id, True, st.state, _f(a.get("current_temperature")), _f(a.get("temperature")), valve,
                    trv_sensor=entity_id in self.trv_rooms)

    def _outdoor(self, v: dict) -> float | None:
        outdoor = None
        ent = self.cfg.get(CONF_OUTDOOR)
        if ent:
            st = self.hass.states.get(ent)
            if st is not None and (time.time() - st.last_updated.timestamp()) < 1800:
                outdoor = _f(st.state)
        if outdoor is None:
            outdoor = v.get("t_ambient")
        # Buitentemperatuur valt soms even weg (bijv. rond het ontdooien). Dan de laatste geldige waarde
        # tot 2 uur aanhouden in plaats van de curve met 5 °C te laten rekenen (setpoint zakte dan 2 K).
        if outdoor is not None:
            self._last_outdoor = (outdoor, time.time())
        elif getattr(self, "_last_outdoor", None) and time.time() - self._last_outdoor[1] < 7200:
            outdoor = self._last_outdoor[0]
        return outdoor

    def _inputs(self, v: dict, status: dict) -> Inputs:
        outdoor = self._outdoor(v)
        price = level = None
        if self.cfg.get(CONF_PRICE):
            st = self.hass.states.get(self.cfg[CONF_PRICE])
            price = _f(st.state) if st is not None else None
        if self.cfg.get(CONF_PRICE_LEVEL):
            st = self.hass.states.get(self.cfg[CONF_PRICE_LEVEL])
            level = st.state if st is not None else None
        need, need_reason = self._dhw_need(v)
        steer = self.v4.steer_now() if self.control_enabled else None
        return Inputs(
            plan_on=None if steer is None else steer["on"],
            plan_supply=None if steer is None else steer["supply"],
            now=time.monotonic(), wall=time.time(), outdoor=outdoor,
            rooms=[self._room(e) for e in self.cfg.get(CONF_ROOMS, [])],
            f_comp=v.get("f_comp"), t_supply=v.get("t_supply"), t_return=v.get("t_return"),
            fault=v.get("fault_active"), defrost=v.get("defrost"),
            set_769=v.get("set_heating"), on_773=v.get("on_off"), power_775=v.get("power_mode"),
            dhw_top=v.get("dhw_top"), dhw_bottom=v.get("dhw_bottom"), pt_restart_diff=v.get("pt_restart_diff"),
            dhw_set=v.get("pt_set"), t_source_in=v.get("t_source_in"),
            pomp_t_power_w=v.get("pt_pm_w"), disinfection=v.get("disinfection"),
            price=price, price_level=level, critical_ok=bool(status.get(1, {}).get("ok")),
            price_rank=self._dhw_rank(v) if self.plan_enabled else None,
            dhw_eff=bool(self.dhw_eff.get("actief")),
            plan_offset=self._effective_offset() if self._plan_active() and steer is None else None,
            dhw_need=need, dhw_need_reason=need_reason, vacation=self.vacation_active(time.time()),
            supply_model=self._supply_ema if self.room_control else None,
            supply_weight=self._supply_weight if self.room_control else 0.0,
            block_limit=self._block_limit(time.time()), block_given=True)

    def _dhw_rank(self, v: dict) -> float | None:
        """Rang van nu voor tapwater: stroomprijs gedeeld door de verwachte COP van Pomp T (warm bronwater telt mee).
        Zonder genoeg prijzen: gewoon de prijsrang."""
        now = time.time()
        hour = now - now % 3600
        hours = []
        for i in range(24):
            t = hour + i * 3600
            p = self.planner._mean(t, t + 3600)  # noqa: SLF001
            hours.append((p, self.v4.heating_at(t)))
        top = _f(v.get("dhw_top")) if v else None
        # bronwater van nu = het geleerde gemiddelde voor de huidige stand (stookt / staat stil), niet de momentwaarde:
        # die piekt aan het eind van een warmtepompblok (vlak voor de stop) en maakte 'nu' dan ten onrechte het
        # gunstigste moment, waarna Pomp T de kring leegtrok terwijl de warmtepomp in zijn herstartpauze stond.
        src_now = self.ptcop.source_for(self.v4.heating_at(hour)) if (self.ptcop.src_on or self.ptcop.src_off) \
            else (_f(v.get("t_source_in")) if v else None)
        rank, cop_now = effective_rank(self.planner.price_now(now), src_now, hours, self.ptcop, max(45.0, top or 50.0))
        if rank is None:
            self.dhw_eff = {"actief": False}
            return self.planner.rank_now(now)
        cops = [(t, p, self.ptcop.cop(self.ptcop.source_for(h), 50.0)) for t, (p, h) in
                zip((hour + i * 3600 for i in range(24)), hours) if p is not None]
        best = sorted(cops, key=lambda x: x[1] / x[2] if x[1] >= 0 else x[1] * x[2])[:max(1, len(cops) // 4)]
        self.dhw_eff_hours = sorted(t for t, _p, _c in best)
        self.dhw_eff = {"actief": True, "rang_nu": round(rank, 2),
                        "cop_pomp_t_nu": None if cop_now is None else round(cop_now, 2),
                        **self.ptcop.summary()}
        return rank

    def _effective_offset(self) -> float:
        """Prijs-offset waarmee de aanvoer meegaat: met de kamerregeling het gemiddelde van wat de kamers
        werkelijk krijgen (per kamer begrensd, afwezig telt niet dubbel), anders die van de planner."""
        offs = [self._room_offset[c.key] for c in self.room_cfgs if c.key in self._room_offset]
        if self.room_control and offs:
            return sum(offs) / len(offs)
        return self.planner.offset

    # ------------------------------------------------------------ vakantiemodus
    def vacation_preheat_from(self) -> float | None:
        if not self.vacation_return:
            return None
        return self.vacation_return - self.planner.s.vacation_preheat_h * 3600

    def vacation_active(self, now: float) -> bool:
        """Vakantiemodus aan en nog niet in de opwarmperiode vóór terugkomst."""
        start = self.vacation_preheat_from()
        return self.vacation_on and (start is None or now < start)

    # ------------------------------------------------------------ bezetting (V4 punt 5)
    def _occ_refresh(self, now: float) -> None:
        for key, cfg in self.occ.cfgs.items():
            on = any((st := self.hass.states.get(e)) is not None and st.state == "on" for e in cfg.entities)
            self.occ.set_now(key, on, now)

    @callback
    def _on_occ(self, event) -> None:
        eid = event.data.get("entity_id")
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None or new.state not in ("on", "off") or (old is not None and old.state == new.state):
            return
        ts = new.last_changed.timestamp()
        for key, cfg in self.occ.cfgs.items():
            if eid in cfg.entities:
                self.occ.event(key, ts, new.state == "on")
        self._occ_refresh(ts)

    # ------------------------------------------------------------ thuiskomst (V4 punt 6)
    @callback
    def _on_person(self, event) -> None:
        self._person_update(time.time())

    @callback
    def _on_away_event(self, event) -> None:
        """Event 'dewarmte_weg' (knop Weg, antwoord 'Hele dag'): geen geleerde thuiskomst tot iemand thuis is."""
        self.arrivals.set_explicit_away()
        self._lead_cache = None
        self._last_room = 0.0                            # meteen nieuwe kamerdoelen
        _LOGGER.info("DeWarmte: expliciet weg gemeld, geen opwarmen op het geleerde ritme")

    def _person_update(self, now: float) -> None:
        known, any_home = False, False
        lat0, lon0 = self.hass.config.latitude, self.hass.config.longitude
        for p in self._persons:
            st = self.hass.states.get(p)
            if st is None or st.state in ("unavailable", "unknown"):
                continue
            known = True
            any_home = any_home or st.state == "home"
            lat, lon = _f(st.attributes.get("latitude")), _f(st.attributes.get("longitude"))
            km = 0.0 if st.state == "home" else (
                distance_km(lat, lon, lat0, lon0) if lat is not None and lon is not None else None)
            self.approach.update(p, now, km)
        if known:
            self.arrivals.event(now, any_home)

    def _anyone_home(self) -> bool:
        return any((st := self.hass.states.get(p)) is not None and st.state == "home" for p in self._persons)

    def _return_info(self, now: float) -> dict | None:
        """Verwachte thuiskomst: de handmatige 'terug om', anders geleerd + afstand (alleen als echt iedereen weg is)."""
        manual = self._return_ts()
        if manual is not None and now < manual + 3600:
            return {"t": manual, "lead": self._preheat_lead(manual, now), "bron": "handmatig",
                    "why": "terug om " + time.strftime("%H:%M", time.localtime(manual))}
        if not self._persons or not self.cfg.get("arrival_learn", True) or self.vacation_on:
            return None
        if self._home() or self._anyone_home():
            return None
        people = [self.approach.state(p, now) for p in self._persons]
        r = effective_return(now, self.arrivals.expected(now), people)
        if r is None:
            return None
        t, why = r
        return {"t": t, "lead": self._preheat_lead(t, now), "bron": "geleerd", "why": why}

    def _preheat_lead(self, ret: float, now: float) -> float:
        """Opwarmtijd in uren, uit het huismodel (vijf minuten onthouden); anders de vaste instelling."""
        fallback = self.planner.s.return_preheat_h
        c = self._lead_cache
        if c is not None and now - c[0] < 300 and abs(c[1] - ret) < 900:
            return c[2]
        lead = None
        try:
            targets = {}
            for cfg in self.room_cfgs:
                if self.rooms_ctl.mode.get(cfg.key, "heat") == "off":
                    continue
                targets[cfg.key] = self._room_target(cfg.key, cfg, ret, True, False, probe=True)[0]
            h = self.v4.preheat_hours(targets, now)
            if h is not None:
                lead = min(max(h + 0.25, 0.5), max(fallback, 4.0))
        except Exception as err:  # noqa: BLE001 - opwarmtijd mag de regeling nooit stoppen
            _LOGGER.debug("Opwarmtijd uit huismodel mislukt: %s", err)
        if lead is None:
            lead = fallback
        self._lead_cache = (now, ret, lead)
        return lead

    def arrival_state(self) -> str:
        r = self._ret
        if r is None:
            return "thuis" if (self._home() or self._anyone_home()) else "onbekend"
        return time.strftime("%H:%M", time.localtime(r["t"]))

    def arrival_attrs(self) -> dict:
        r, now = self._ret, time.time()
        names = {p: ((st := self.hass.states.get(p)) and st.attributes.get("friendly_name")) or p for p in self._persons}
        out = {"thuiskomsten_per_dag": self.arrivals.summary(),
               "geleerde_thuiskomsten": len(self.arrivals.rec),
               "afstand": {names.get(p, p): v for p, v in self.approach.summary(now).items()},
               "bron": None, "uitleg": None, "opwarmen_uur": None, "opwarmen_vanaf": None,
               "expliciet_weg": self.arrivals.explicit_away}
        if r is not None:
            out.update({"bron": r["bron"], "uitleg": r["why"], "opwarmen_uur": round(r["lead"], 2),
                        "opwarmen_vanaf": time.strftime("%H:%M", time.localtime(r["t"] - r["lead"] * 3600))})
        return out

    async def async_relearn(self, key: str) -> str:
        """Kamermodel opnieuw leren: klepmodel, huismodel en kalibratiebewaking van deze kamer vergeten."""
        name = next((c.name for c in self.room_cfgs if c.key == key), key)
        self.rooms_ctl.relearn(key)
        self.v4.relearn(key, time.time())
        self.calib.diff.pop(key, None)
        _LOGGER.warning("DeWarmte: kamermodel %s gewist, leert opnieuw vanaf nu", name)
        await self._store.async_save(self._state())
        self.v4.save(1)
        self.async_update_listeners()
        return name

    async def async_mark(self, text: str) -> None:
        """Aanpassing aan huis of installatie noteren (V4 punt 10)."""
        self.gd.mark(time.time(), text)
        await self._store.async_save(self._state())
        self.async_update_listeners()

    async def async_calibrate(self, key: str, hand: float) -> str:
        """Handmeting voor kamer `key` (0 = correctie wissen). Geeft een korte uitleg terug."""
        name = next((c.name for c in self.room_cfgs if c.key == key), key)
        if hand <= 0:
            self.calib.clear(key)
            msg = f"{name}: kalibratie gewist"
        else:
            off = self.calib.add_reference(key, time.time(), hand)
            msg = (f"{name}: geen recente sensorwaarde, handmeting niet opgeslagen" if off is None
                   else f"{name}: handmeting {hand:.1f} °C opgeslagen, correctie nu {off:+.2f} K")
        _LOGGER.info("Kalibratie: %s", msg)
        self.calib_msg = msg
        await self._store.async_save(self._state())
        self.async_update_listeners()
        return msg

    async def async_set_kids_away(self, on: bool) -> None:
        self.kids_away = on
        self._last_room = 0.0                       # meteen nieuwe kamerdoelen
        self.v4._last_plan = 0.0                    # en opnieuw plannen
        await self._store.async_save(self._state())
        self.async_update_listeners()

    async def async_set_vacation(self, on: bool, reason: str = "handmatig") -> None:
        self.vacation_on = on
        self._plan_info = None
        if not on:
            self.vacation_return = None if reason == "handmatig" else self.vacation_return
        await self._store.async_save(self._state())
        _LOGGER.warning("Vakantiemodus %s (%s)", "AAN" if on else "UIT", reason)
        self.async_update_listeners()

    async def async_set_vacation_return(self, when: float | None) -> None:
        self.vacation_return = when
        await self._store.async_save(self._state())
        self.async_update_listeners()

    async def _vacation_step(self) -> None:
        if self.vacation_on and self.vacation_return and time.time() >= self.vacation_return:
            self.vacation_on = False
            self.vacation_return = None
            await self._store.async_save(self._state())
            await self._notify_both("DeWarmte: welkom thuis",
                                    "Vakantiemodus is automatisch uitgezet; huis en boiler regelen weer normaal.")

    # ------------------------------------------------------------ prijsplanner
    def _plan_active(self) -> bool:
        return self.plan_enabled and self.control_enabled and bool(self.planner.prices)

    async def async_set_plan(self, enabled: bool) -> None:
        self.plan_enabled = enabled
        self._plan_info = None
        await self._store.async_save(self._state())
        self.async_update_listeners()

    def _return_ts(self) -> float | None:
        """Verwachte terugkomst (epoch) uit de input_datetime, of None."""
        ent = self.cfg.get(CONF_RETURN)
        st = self.hass.states.get(ent) if ent else None
        if st is None or st.state in ("unavailable", "unknown", ""):
            return None
        ts = _f(st.attributes.get("timestamp"))
        if ts is None or not st.attributes.get("has_date", True):
            return None
        return ts

    def _home(self) -> bool:
        ent = self.cfg.get(CONF_PRESENCE)
        if not ent:
            return True
        st = self.hass.states.get(ent)
        if st is None or st.state in ("unavailable", "unknown"):
            return True
        return st.state in ("on", "home") or (st.state.isdigit() and int(st.state) > 0)

    async def _fetch_prices(self) -> None:
        svc = (self.cfg.get(CONF_PRICE_SERVICE) or "tibber.get_prices").strip()
        if "." not in svc:
            return
        domain, name = svc.split(".", 1)
        if not self.hass.services.has_service(domain, name):
            self._price_error = f"dienst {svc} niet gevonden"
            return
        today = time.strftime("%Y-%m-%d")
        end = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
        try:
            resp = await self.hass.services.async_call(
                domain, name, {"start": f"{today} 00:00:00", "end": f"{end} 23:59:59"},
                blocking=True, return_response=True)
        except Exception as err:  # noqa: BLE001 - prijzen zijn optioneel
            self._price_error = str(err)
            _LOGGER.warning("Prijzen ophalen via %s mislukt: %s", svc, err)
            return
        rows = []
        prices = (resp or {}).get("prices", resp)
        if isinstance(prices, dict):
            for val in prices.values():
                if isinstance(val, list):
                    rows = val
                    break
        elif isinstance(prices, list):
            rows = prices
        n = self.planner.set_prices(rows, time.time())
        self._price_error = None if n else "geen prijzen in antwoord"

    async def _plan_step(self) -> None:
        now = time.time()
        if now - self._last_price_fetch >= 1800 or (not self.planner.prices and now - self._last_price_fetch >= 300):
            self._last_price_fetch = now
            await self._fetch_prices()
        if now - self._last_plan < 60:
            return
        self._last_plan = now
        p = self.planner
        p.update_offset(now)
        home = self._home()
        vac = self.vacation_active(now)
        rooms: dict[str, dict] = {}
        for ent in self.cfg.get(CONF_ROOMS, []):
            if self.room_control and ent in self.rooms_ctl.rooms:
                info = self.room_info.get(ent) or {}
                rooms[ent] = {"doel": info.get("target"), "nu": info.get("target"), "reden": info.get("target_reason"),
                              "afkoeling_k_per_uur": p.cool_rate.get(ent), "klep": info.get("valve")}
                continue
            st = self.hass.states.get(ent)
            if st is None or st.state in ("unavailable", "unknown", "off"):
                rooms[ent] = {"status": "uit" if st is not None and st.state == "off" else "niet beschikbaar"}
                # Kamer uit: vergeet ons laatste doel, anders lijkt het doel na weer aanzetten (vaak 7 °C)
                # een handmatige wijziging en blijft de kamer tot 3 uur ongestuurd.
                p.last_written.pop(ent, None)
                p.override_until.pop(ent, None)
                continue
            a = st.attributes
            cur_t, valve = _f(a.get("current_temperature")), _f(a.get("valve_open_percent"))
            p.learn(ent, cur_t, valve, now)
            current = _f(a.get("temperature"))
            last = p.last_written.get(ent)
            if last and current is not None and abs(current - last[0]) <= 0.05:
                p.override_until.pop(ent, None)          # weer terug op ons doel (bijv. na raam dicht)
            if vac:
                target, why = p.s.vacation_room, "vakantiemodus"
            else:
                target, why = p.room_target(ent, a.get("preset_temperatures") or {}, home, now, current)
            rooms[ent] = {"doel": target, "nu": current, "reden": why,
                          "afkoeling_k_per_uur": p.cool_rate.get(ent)}
            writable = self.control_enabled if vac else self._plan_active()
            if target is None or not writable or current is None or abs(target - current) < 0.25:
                if target is not None and current is not None and abs(target - current) < 0.25 and not last:
                    p.wrote(ent, current, now)
                continue
            try:
                await self.hass.services.async_call("climate", "set_temperature",
                                                    {"entity_id": ent, "temperature": target}, blocking=True)
                ok, err = True, None
                p.wrote(ent, target, now)
            except Exception as exc:  # noqa: BLE001
                ok, err = False, str(exc)
            item = {"time": time.strftime("%H:%M"), "name": f"kamerdoel {a.get('friendly_name', ent)}",
                    "register": ent, "old": f"{current:g} °C", "new": f"{target:g} °C", "why": why,
                    "ok": ok, "error": err}
            self._log_action(item)
            _LOGGER.info("Kamerdoel %s: %s → %s (%s)%s", ent, current, target, why, "" if ok else f" FOUT {err}")
        self.plan_rooms = rooms
        self._plan_info = None                       # na een nieuwe planstap opnieuw opbouwen

    def plan_info(self) -> dict:
        """Planner-overzicht voor de sensor. De 24-uursplanning is rekenwerk: hooguit 1x per minuut."""
        now = time.time()
        if self._plan_info is None or now - self._plan_info_t >= 60:
            self._plan_info, self._plan_info_t = self._build_plan_info(now), now
        return self._plan_info

    def _build_plan_info(self, now: float) -> dict:
        p = self.planner
        return {"actief": self._plan_active(), "vakantiemodus": self.vacation_active(now), "reden": p.reason, "blok": p.block(now), "thuis": self._home(),
                "venster_uur": round(p.window_h, 1), "prijsrang_nu": p.rank_now(now),
                "prijs_nu": p.price_now(now), "fout": self._price_error, "kamers": self.plan_rooms,
                "afkoelsnelheid": p.cool_rate, "planning": p.plan(now)}

    # ------------------------------------------------------------ zelflerende kamerregeling
    async def async_set_room_control(self, on: bool) -> None:
        """Aan: DeWarmte stuurt de TRV-kleppen en fans zelf. Uit: TRV's krijgen hun eigen regeling terug."""
        if on and not self.room_cfgs:
            from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415
            raise HomeAssistantError("Vul eerst de kamerregeling in bij de opties van DeWarmte.")
        was, self.room_control = self.room_control, on
        if on and not was:
            # oude bijsturing (gemaakt met VTherm-kleppen) niet meenemen
            self.engine.offset = self.engine.trim = 0.0
            self.engine.trim_reason = "kamerregeling gestart"
            for rs in self.rooms_ctl.state.values():
                rs.u = None
            self._last_room = 0.0
        if not on and was:
            await self._hand_back()
        await self._store.async_save(self._state())
        _LOGGER.warning("Kamerregeling %s", "AAN" if on else "UIT")
        self.async_update_listeners()

    async def _hand_back(self) -> None:
        """TRV's weer zelf laten regelen: klep volledig vrij (opening 100 / closing 0), setpoint = kamerdoel."""
        for cfg in self.room_cfgs:
            target = (self.room_info.get(cfg.key) or {}).get("target")
            await self._svc("number", "set_value", {"entity_id": cfg.opening, "value": 100})
            await self._svc("number", "set_value", {"entity_id": cfg.closing, "value": 0})
            if target:
                await self._svc("climate", "set_temperature", {"entity_id": cfg.trv, "temperature": target})
            if cfg.fan:
                await self._svc("fan", "turn_off", {"entity_id": cfg.fan})

    async def async_room_set_temperature(self, key: str, temp: float) -> None:
        """Handmatig kamerdoel tot het volgende dag/nacht-blok (max. override_max_h uur)."""
        now = time.time()
        p = self.planner
        if key in p.capped:
            temp = min(temp, p.s.room_max)
        until = min(p._next_boundary(now, key), now + p.s.override_max_h * 3600)   # noqa: SLF001
        self.rooms_ctl.manual[key] = (float(temp), until)
        self._last_room = 0.0
        await self._room_step(self._last_values)
        self.async_update_listeners()

    async def async_room_set_mode(self, key: str, mode: str) -> None:
        self.rooms_ctl.mode[key] = "off" if mode == "off" else "heat"
        self._last_room = 0.0
        await self._room_step(self._last_values)
        self.async_update_listeners()

    async def async_room_auto(self, key: str) -> None:
        self.rooms_ctl.manual.pop(key, None)
        self._last_room = 0.0
        await self._room_step(self._last_values)
        self.async_update_listeners()

    async def _room_io_all(self, jobs: list[tuple], now: float) -> None:
        results = await asyncio.gather(*(self._room_io(*j, now) for j in jobs), return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                _LOGGER.warning("Kamerregeling: aansturen mislukt: %r", res)

    async def _room_io(self, cfg, dec: dict, write: bool, old_pct, fan_write: bool, target, trv,
                       now: float) -> None:
        key = cfg.key
        rs = self.rooms_ctl.state[key]
        if write:
            pct = int(round(dec["u"] * 100))
            errors = [e for e in (await self._svc("number", "set_value", {"entity_id": cfg.opening, "value": pct}),
                                  await self._svc("number", "set_value", {"entity_id": cfg.closing, "value": 100 - pct}))
                      if e]
            if errors:
                rs.trv_ok = False
            item = {"time": time.strftime("%H:%M"), "name": f"klep {cfg.name}", "register": cfg.opening,
                    "old": "?" if old_pct is None else f"{old_pct} %", "new": f"{pct} %", "why": dec["why"],
                    "ok": not errors, "error": "; ".join(errors) or None}
            self._log_action(item)
        if trv is not None and trv.state not in ("unavailable", "unknown"):
            if trv.state == "off":
                await self._svc("climate", "set_hvac_mode", {"entity_id": cfg.trv, "hvac_mode": "heat"})
            trv_t = _f(trv.attributes.get("temperature"))
            # TRV-setpoint ruim boven het kamerdoel: anders gaat de TRV op zijn eigen (te warme) sensor
            # "idle" en knijpt hij de klep zelf dicht. DeWarmte bepaalt de klep; bij teruggeven = kamerdoel.
            sp = None if target is None else min(TRV_SETPOINT_MAX, round((target + TRV_SETPOINT_MARGIN) * 2) / 2)
            if (sp is not None and (trv_t is None or abs(trv_t - sp) >= 0.5)
                    and now - self._trv_set.get(key, 0) >= 600):
                self._trv_set[key] = now
                await self._svc("climate", "set_temperature", {"entity_id": cfg.trv, "temperature": sp})
        if fan_write:
            pct = int(round(dec["fan"] * 100))
            err = await self._svc("fan", "set_percentage", {"entity_id": cfg.fan, "percentage": pct}) if pct \
                else await self._svc("fan", "turn_off", {"entity_id": cfg.fan})
            if err:
                rs.fan_t = 0.0

    async def _on_fan_tick(self, _now=None) -> None:
        """Fans geleidelijk: elke 12 s 1 % richting het doel van de kamerregeling (stil op- en afbouwen)."""
        ctl = self.rooms_ctl
        if not self.room_control:
            return
        now = time.time()
        for key, good in list(self._fan_ramp_ok.items()):
            cfg = ctl.rooms.get(key)
            new = ctl.fan_tick(key, now) if good and cfg is not None else None
            if new is None:
                continue
            ctl.wrote_fan(key, new, now)
            pct = int(round(new * 100))
            err = await self._svc("fan", "set_percentage", {"entity_id": cfg.fan, "percentage": pct}) if pct \
                else await self._svc("fan", "turn_off", {"entity_id": cfg.fan})
            if err:
                ctl.state[key].fan_t = 0.0

    def _stale(self, entity_id: str | None, now: float) -> bool:
        """Kamersensor die al SENSOR_STALE_S niets heeft gemeld: niet meer gebruiken (terugval: TRV-sensor)."""
        st = self.hass.states.get(entity_id) if entity_id else None
        seen = getattr(st, "last_reported", None) or getattr(st, "last_updated", None) if st is not None else None
        try:
            return seen is not None and now - seen.timestamp() > SENSOR_STALE_S
        except (AttributeError, TypeError):
            return False

    async def _svc(self, domain: str, service: str, data: dict) -> str | None:
        try:
            await asyncio.wait_for(self.hass.services.async_call(domain, service, data, blocking=True), 30)
            return None
        except asyncio.TimeoutError:
            _LOGGER.info("%s.%s %s: geen antwoord binnen 30 s", domain, service, data.get("entity_id"))
            return "geen antwoord binnen 30 s"
        except Exception as err:  # noqa: BLE001 - een TRV die niet antwoordt mag de regeling niet stoppen
            _LOGGER.info("%s.%s %s mislukt: %s", domain, service, data.get("entity_id"), err)
            return str(err)

    def _num(self, entity_id: str | None) -> float | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        return None if st is None else _f(st.state)

    def _room_target(self, key: str, cfg, now: float, home: bool, vac: bool,
                     probe: bool = False, probe_offset: float | None = None) -> tuple[float | None, str]:
        """probe=True: doel voor een (toekomstig) tijdstip uitrekenen zonder prijs-offset en zonder iets te
        onthouden of te wissen (voor het V4-plan)."""
        p = self.planner
        if vac:
            return p.s.vacation_room, "vakantiemodus"
        kids_away = bool(getattr(cfg, "kid", False) and self.kids_away)
        if kids_away:
            home = False                                  # kinderkamer: niemand thuis, ook geen thuiskomst-opwarmen
        occ_away, occ_why = False, ""
        if home and not vac and key in self.occ.cfgs:
            occ_ok, occ_why = self.occ.occupied(key, now, live=not probe)
            if not occ_ok:
                home, occ_away = False, True              # kamer niet in gebruik: afwezig-doel van de kamer
        man = self.rooms_ctl.manual.get(key)
        if man and now < man[1]:
            return man[0], "handmatig tot " + time.strftime("%H:%M", time.localtime(man[1]))
        if man and not probe:
            self.rooms_ctl.manual.pop(key, None)
        away = p.s.away_drop if cfg.away is None else cfg.away
        if cfg.away_day is not None:
            away = 0.0                                    # vaste afwezig-temperatuur: dure stroom mag er nog af (tot min=)
        ret_why = ""
        ri = None if home or kids_away or occ_away else self._ret
        if ri is not None and now < ri["t"] + 3600:
            start = ri["t"] - ri["lead"] * 3600
            if now >= start:
                home, ret_why = True, f" (opwarmen voor thuiskomst: {ri['why']})"
            else:
                if ri["bron"] == "handmatig":
                    away += p.s.away_long_extra
                ret_why = f" ({ri['why']}; opwarmen vanaf {time.strftime('%H:%M', time.localtime(start))})"
        down = p.s.band_down if cfg.price_down is None else cfg.price_down
        off = p.offset if self._plan_active() and not probe else (probe_offset or 0.0)
        off = max(off, -down)                            # duur: per kamer begrensd
        if not home and off < 0:
            off = min(0.0, off + away)                   # afwezig en duur stapelen niet: de grootste telt
        if not probe:
            self._room_offset[key] = off
        day, night = cfg.day, cfg.night
        if cfg.cold_below is not None:
            to = self._outdoor(self._last_values) if self._last_values and not probe else None
            if to is not None:
                if to <= cfg.cold_below:
                    self._cold_rooms.add(key)
                elif to >= cfg.cold_below + 1.0:
                    self._cold_rooms.discard(key)
            if key in self._cold_rooms:
                day, night = cfg.cold_day, cfg.cold_night
        if cfg.away_day is not None:
            a_day, a_night = min(day, cfg.away_day), min(night, cfg.away_night)
        else:
            a_day, a_night = day - away, night - away
        presets = {"comfort_temp": day, "eco_temp": night,
                   "comfort_away_temp": a_day, "eco_away_temp": a_night}
        target, why = p.room_target(key, presets, home, now, None, offset=off, band_down=down,
                                    cold=key in self._cold_rooms, probe=probe)
        if key in self._cold_rooms:
            why = f"{why} (koud buiten: {day:g}/{night:g})"
        if cfg.floor is not None and target is not None and target < cfg.floor:
            target, why = cfg.floor, f"{why}, minimum {cfg.floor:g}"
        if kids_away:
            why = f"{why} (kinderen afwezig)"
        elif occ_why:
            why = f"{why} ({occ_why})"
        blk = self._block_ahead(now)
        if blk is not None and target is not None and home and not occ_away and not kids_away:
            pre = target + 1.0                                 # voorverwarmen vóór dure stroom
            if key in p.capped:
                pre = min(pre, max(target, p.s.room_max))
            if pre > target:
                target, why = pre, f"{why} +1 vóór dure stroom vanaf {time.strftime('%H:%M', time.localtime(blk))}"
        return target, why + ret_why

    def _block_limit(self, now: float) -> float | None:
        """Stroomprijs vanaf waar niet gestookt wordt (tenzij een kamer onder block_floor komt).
        Iemand thuis: alleen de vaste grens (price_block). Niemand thuis: ook in de duurste uren van het komende
        etmaal (block_share), mits zo'n uur echt duurder is dan gewoon (≥ 10 % boven de mediaan)."""
        s = self.settings
        lim = s.price_block or None
        if not s.block_share or self._home():
            return lim
        hour = now - now % 3600
        ps = [p_ for p_ in (self.planner._mean(hour + i * 3600, hour + (i + 1) * 3600)  # noqa: SLF001
                            for i in range(24)) if p_ is not None]
        if len(ps) < 8:
            return lim
        desc = sorted(ps, reverse=True)
        rel = desc[max(1, round(s.block_share * len(ps))) - 1]
        med = sorted(ps)[len(ps) // 2]
        rel = max(rel, med * 1.1) if med > 0 else rel
        return rel if lim is None else min(rel, lim)

    def _block_ahead(self, now: float) -> float | None:
        """Begint binnen 3 uur een uur met stroom ≥ de niet-stoken-grens (en is het nu nog goedkoper)? Dan dat tijdstip."""
        lim = self._block_limit(now)
        if lim is None:
            return None
        cur = self.planner._mean(now - now % 900, now - now % 900 + 900)  # noqa: SLF001
        if cur is None or cur >= lim:
            return None
        hour = now - now % 3600
        for i in range(1, 4):
            t = hour + i * 3600
            p_ = self.planner._mean(t, t + 3600)  # noqa: SLF001
            if p_ is not None and p_ >= lim:
                return t
        return None

    async def _room_step(self, v: dict) -> None:
        if not self.room_cfgs:
            return
        now = time.time()
        if now - self._last_room < 60:
            return
        self._last_room = now
        ctl, p = self.rooms_ctl, self.planner
        active = self.room_control and self.control_enabled
        home, vac = self._home(), self.vacation_active(now)
        to = self._outdoor(v) if v else None
        flowing = bool(v.get("circulation_ao")) if v else False
        d = self._last_decision or {}
        curve = self.settings.curve_start - self.settings.curve_slope * (to if to is not None else 5.0)
        ts_meas = v.get("t_supply") if v else None
        ts_ctrl = d.get("supply_target") or curve
        # warmtepomp maakt echt warmte: compressor draait en ontdooit niet (antivries/stilstand: alleen pomp)
        heat_on = bool(v) and (_f(v.get("f_comp")) or 0) > 0 and not v.get("defrost")
        targets: dict[str, float | None] = {}
        temps: dict[str, float | None] = {}
        jobs: list[tuple] = []
        fans_ok: set[str] = set()
        ctl.set_defrost(bool(v.get("defrost")) if v else False, now)
        try:
            self._ret = self._return_info(now)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Thuiskomst bepalen mislukt: %s", err)
            self._ret = None
        for cfg in self.room_cfgs:
            key, rs = cfg.key, ctl.state[cfg.key]
            trv = self.hass.states.get(cfg.trv)
            if any((w := self.hass.states.get(e)) is not None and w.state == "on" for e in cfg.windows):
                ctl.window_contact(key, now)                    # raamcontact open (V4)
            tr_raw = None if self._stale(cfg.sensor, now) else self._num(cfg.sensor)
            stale = tr_raw is None and cfg.sensor is not None
            trv_t = _f(trv.attributes.get("current_temperature")) if trv is not None else None
            tr = self.calib.apply(key, now, tr_raw)            # handmeting-correctie (V4 punt 8)
            self.calib.feed_trv(key, now, tr_raw, trv_t)
            if tr is None and trv is not None:
                tr = trv_t
            fan_st = self.hass.states.get(cfg.fan) if cfg.fan else None
            fan_ok = fan_st is not None and fan_st.state not in ("unavailable", "unknown")
            if fan_ok:
                pct = _f(fan_st.attributes.get("percentage"))
                rs.fan = (pct or 0) / 100 if fan_st.state == "on" else 0.0
            elif cfg.fan:
                rs.fan = 0.0
            if fan_ok:
                fans_ok.add(cfg.key)
            if cfg.fan:
                rs.fan_known = fan_ok
                rs.fan_down_since = None if fan_ok else (rs.fan_down_since or now)
            opening, closing = self._num(cfg.opening), self._num(cfg.closing)
            if not active:
                # meekijken en leren met de kleppen die VTherm/de TRV zelf stuurt
                old = self.hass.states.get(key)
                valve = _f(old.attributes.get("valve_open_percent")) if old is not None else None
                if valve is None and opening is not None and closing is not None:
                    valve = min(opening, 100 - closing)
                rs.u, rs.trv_ok = (None if valve is None else valve / 100), True
            else:
                if rs.u is None and opening is not None and closing is not None and abs(opening + closing - 100) <= 1:
                    rs.u, rs.u_t = opening / 100, now - 3600         # bestaande stand overnemen, meteen bijsturen mag
                if rs.u is not None and opening is not None and now - rs.u_t > 180:
                    rs.trv_ok = abs(opening - rs.u * 100) <= 1.5
            ctl.observe(key, now, tr, to, ts_meas if flowing else ts_ctrl, flowing)
            target, t_why = self._room_target(key, cfg, now, home, vac)
            targets[key], temps[key] = target, tr
            ctrl_t = target
            v4c = self.v4.charge_now()
            pump_on = self.engine.demand if v4c is None else v4c > 0
            if target is not None and pump_on and ctl.mode.get(key, "heat") != "off":
                # pomp draait: kamers laden mee tot doel + marge (V4-plan: tot +1 K in de warme uren)
                ctrl_t = target + (self.engine.s.charge_k if v4c is None else v4c)
                if key in p.capped:
                    ctrl_t = min(ctrl_t, max(target, p.s.room_max))
            t_rad = None if not cfg.rad or self._stale(cfg.rad, now) else self._num(cfg.rad)
            dec = ctl.decide(key, now, tr, ctrl_t, to, ts_ctrl, flowing,     # setpoint: geen klepgeschuif bij opstarten
                             ts_meas=_f(ts_meas) if flowing else None, heat_on=heat_on, t_rad=t_rad)
            if active:
                write = dec["write"] or (not rs.trv_ok and now - rs.u_t >= 600)     # niet bevestigd: opnieuw
                old_pct = None if rs.u is None else int(round(rs.u * 100))
                if write:
                    ctl.wrote_valve(key, dec["u"], now)
                fan_write = bool(cfg.fan and fan_ok and dec["fan_write"])
                if cfg.fan:
                    self._fan_ramp_ok[key] = bool(fan_ok)
                if fan_write:
                    ctl.wrote_fan(key, dec["fan"], now)
                jobs.append((cfg, dec, write, old_pct, fan_write, target, trv))
            m = ctl.models[key]
            valve_now = None if rs.u is None else round(rs.u * 100)
            p.learn(key, tr, valve_now, now)
            self.room_info[key] = {
                "name": cfg.name, "current": tr, "target": target, "target_reason": t_why,
                "mode": ctl.mode.get(key, "heat"), "manual": key in ctl.manual, "valve": valve_now,
                "valve_want": None if dec["u"] is None else round(dec["u"] * 100), "valve_reason": dec["why"],
                "fan": round(rs.fan * 100) if cfg.fan else None, "fan_ok": fan_ok if cfg.fan else None,
                "radiator": t_rad,
                "window": now < rs.window_until, "trv_ok": rs.trv_ok, "sensor_stale": stale,
                "calib": self.calib.summary(key, now),
                "charge_target": ctrl_t, "heating": flowing and (rs.u or 0) > 0,
                "model": {"afgifte_a": round(m.a, 3), "fan_af": round(m.af, 3) if cfg.fan else None,
                          "verlies_b": round(m.b, 4), "winst_d": round(m.d, 2),
                          "geleerd": round(m.confidence * 100), "metingen": m.n_all,
                          "voorspelfout_k_per_uur": None if m.err is None else round(m.err, 2)}}
            if active:
                # warmtevraag: bij koud water telt de klep die de kamer zou willen (de echte klep staat dan dicht)
                valve_dem = valve_now
                if rs.cold and rs.u_demand is not None:
                    valve_dem = max(valve_now or 0, round(rs.u_demand * 100))
                self._room_inputs[key] = Room(key, tr is not None, ctl.mode.get(key, "heat"), tr, target,
                                              valve_dem, trv_sensor=key in self.trv_rooms)
        if jobs and (self._room_task is None or self._room_task.done()):
            # TRV's/fans op de achtergrond aansturen: een Zigbee-TRV die niet antwoordt mag de
            # warmtepompregeling niet ophouden (ZHA wacht soms tientallen seconden per poging).
            self._room_task = self.hass.async_create_task(self._room_io_all(jobs, now), "dewarmte_kamers")
        # aanvoer kiezen op het gewone kamerdoel: voorverwarmen op prijs loopt via de feedforward
        lift = max(0.0, self.planner.offset if self._plan_active() else 0.0)
        base_targets = {k: (None if t is None else t - lift) for k, t in targets.items()}
        need = ctl.supply_need(base_targets, to, curve, temps, now, fans_ok)
        if active and need["supply"] is not None:
            # traag volgen (tijdconstante 30 min), zodat de aanvoer niet springt
            if self._supply_ema is None or self._supply_t is None:
                self._supply_ema = need["supply"]
            else:
                a = 1 - math.exp(-max(0.0, now - self._supply_t) / 1800)
                self._supply_ema = round(self._supply_ema + a * (need["supply"] - self._supply_ema), 2)
            self._supply_t = now
            self._supply_weight = need["weight"]
        elif not active:
            self._supply_ema, self._supply_t, self._supply_weight = None, None, 0.0
        self.supply_info = {**need, "gevolgd": self._supply_ema, "stooklijn": round(curve, 1), "actief": active}

    def rooms_summary(self) -> dict:
        return {"actief": self.room_control, "aanvoer": self.supply_info,
                "kamers": {k: {kk: vv for kk, vv in i.items() if kk != "model"} | {"model": i.get("model")}
                           for k, i in self.room_info.items()}}

    # ------------------------------------------------------------ hoofdcyclus
    async def _async_update_data(self) -> dict:
        await self._poll()
        values = R.decode_all(self._raw, time.monotonic())
        status = self._status()
        await self._vacation_step()
        await self._plan_step()
        try:
            await self._room_step(values)
        except Exception:  # noqa: BLE001 - de kamerregeling mag de warmtepompregeling nooit stoppen
            _LOGGER.exception("Kamerregeling: fout in stap (warmtepompregeling gaat door)")
        decision = self.engine.update(self._inputs(values, status))
        await self._execute(decision)
        await self._disinfect_step(values)
        await self._vent_step()
        await self._auto_disinfection(decision)
        await self._insights_step(values, decision, status)
        if self.service_until and not self.service_mode:
            self.service_until = 0.0
            _LOGGER.warning("Servicemodus automatisch UIT")
        self.report.sample(values, decision)
        self.cop.update(values, bool(values.get("defrost")))
        try:
            self.ptcop.feed(time.time(), _f(values.get("pt_pm_energy")), _f(values.get("pt_hm_energy")),
                            _f(values.get("pt_pm_w")), _f(values.get("t_source_in")), _f(values.get("dhw_top")),
                            (_f(values.get("ao_pm_w")) or 0) > 300 or (_f(values.get("f_comp")) or 0) > 0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Pomp T COP bijhouden mislukt: %s", err)
        try:
            self.gd.feed(time.time(), self._outdoor(values), _f(values.get("ao_pm_energy")),
                         _f(values.get("ao_hm_energy")), bool((self._last_decision or {}).get("source_support")
                                                               or (self._last_decision or {}).get("source_hold")),
                         _f(values.get("pt_pm_energy")), self.planner.price_now(time.time()))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Graaddagen bijhouden mislukt: %s", err)
        try:
            self.v4.feed(values, decision)
            await self.v4.async_tick()
        except Exception:  # noqa: BLE001 - V4 (meekijken) mag de regeling nooit stoppen
            _LOGGER.exception("V4: fout in meetpunt/planning (regeling gaat door)")
        self.report.sample_rooms(self.room_info if self.room_control else
                                 {r["id"]: r for r in self._room_rows()})
        self._last_values, self._last_decision = values, decision

        if decision["summary"] != self._last_summary:
            self._last_summary = decision["summary"]
            _LOGGER.debug("Gepland: %s | blokkades: %s", decision["summary"], ", ".join(decision["blocks"]) or "geen")
        state = self._state()
        quiet = {k: x for k, x in state.items() if k != "week"}        # weekcijfers veranderen elke cyclus
        if quiet != self._saved or time.monotonic() - self._saved_t >= 600:
            self._saved, self._saved_t = quiet, time.monotonic()
            self._store.async_delay_save(self._state, 5)
        if time.monotonic() - self._last_obs >= 60:
            self._last_obs = time.monotonic()
            self.hass.async_add_executor_job(self._obs.append, self._obs_row(values, decision, status))
        return {"v": values, "d": decision, "s": status}

    @staticmethod
    def _obs_row(v: dict, d: dict, s: dict) -> dict:
        row = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")}
        for key in ("t_ambient", "t_supply", "t_return", "f_comp", "run_state_1", "relay_2", "fault_code",
                    "set_heating", "mode", "on_off", "power_mode", "control_method", "ao_hm_flow", "ao_hm_kw",
                    "ao_pm_w", "pt_pm_w", "dhw_top", "dhw_bottom", "t_source_in", "pt_set", "cop_ao"):
            row[key] = v.get(key)
        for key in ("outdoor_used", "heat_demand", "demand_level", "worst_deficit", "base_curve", "room_boost",
                    "feedforward", "trim", "trim_reason",
                    "offset", "supply_target", "shortfall", "unit_on_desired", "source_support", "source_hold", "run_keep",
                    "power_mode_desired", "dhw_setpoint_advice", "legionella_days", "summary", "blocks"):
            row[key] = d.get(key)
        row["bus_ok"] = all(x["ok"] for x in s.values())
        row["base_load"] = d.get("base_load")
        return row
