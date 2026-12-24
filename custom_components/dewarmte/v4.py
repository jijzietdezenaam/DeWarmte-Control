"""V4-laag in Home Assistant: meetpunten verzamelen, 's nachts leren, elk uur een plan maken (meekijken).

Stuurt in deze fase niets aan. Alles staat in sensoren en op het dashboard, zodat je kunt zien wat het
plan had gedaan en of de voorspellingen kloppen.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from . import house as H
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

FIT_HOUR = 3                     # elke nacht om 03:30 leren en scoren
FIT_MIN = 30
PLAN_EVERY_S = 3600
WEATHER_DEFAULT = "weather.forecast_home"


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class V4:
    def __init__(self, coord) -> None:
        self.c = coord
        self.hass = coord.hass
        self._store = Store(self.hass, 1, f"{DOMAIN}.v4")
        self.acc = H.Accumulator()
        self.samples = H.Samples()
        self.params: dict[str, H.RoomParams] = {}
        self.emitters: dict[str, float] = {}
        self.cop = H.CopMap()
        self.fc = H.ForecastTracker()
        self.scores: list[dict] = []          # per nacht: {"datum", "1u": {...}, "4u": {...}, "12u": {...}}
        self.plan: dict | None = None
        self.forecast: list[dict] = []
        self.status = "opstarten"
        self._last_plan = 0.0
        self._last_fit_day: str | None = None
        self._busy = False
        self._backfilled = False
        self.steer_on = False                 # schakelaar 'V4-plan stuurt'
        self.fallback_until = 0.0
        self.fallback_why: str | None = None
        self.energy: list[dict] = []          # per dag: gemeten kWh en wat de huidige regeling (model) had gedaan
        self.objective = H.OBJ_EUR_KWH        # waarop het plan stuurt (punt 3)
        self._occ_backfilled = False
        self._arr_backfilled = False
        self._gd_backfilled = False

    # ------------------------------------------------------------------ opslag
    @property
    def rooms(self) -> list[str]:
        return [r.key for r in self.c.room_cfgs]

    async def async_setup(self) -> None:
        st = await self._store.async_load() or {}
        self.samples = H.Samples(st.get("samples"))
        self.params = {k: H.RoomParams.load(v) for k, v in (st.get("params") or {}).items()}
        self.emitters = st.get("emitters") or {}
        self.cop = H.CopMap(st.get("cop"))
        self.fc = H.ForecastTracker(st.get("fc"))
        self.scores = st.get("scores") or []
        self._last_fit_day = st.get("last_fit_day")
        self._backfilled = bool(st.get("backfilled"))
        self.steer_on = bool(st.get("steer_on"))
        self._occ_backfilled = bool(st.get("occ_backfilled"))
        self._arr_backfilled = bool(st.get("arr_backfilled"))
        self._gd_backfilled = bool(st.get("gd_backfilled"))
        self.objective = st.get("objective") if st.get("objective") in H.OBJECTIVES else H.OBJ_EUR_KWH
        self.energy = st.get("energy") or []

    def _export(self) -> dict:
        return {"samples": self.samples.export(), "params": {k: p.export() for k, p in self.params.items()},
                "emitters": self.emitters, "cop": self.cop.export(), "fc": self.fc.export(),
                "scores": self.scores[-60:], "last_fit_day": self._last_fit_day, "backfilled": self._backfilled,
                "steer_on": self.steer_on, "energy": self.energy[-60:], "objective": self.objective,
                "occ_backfilled": self._occ_backfilled,
                "arr_backfilled": self._arr_backfilled,
                "gd_backfilled": self._gd_backfilled}

    def save(self, delay: float = 30) -> None:
        self._store.async_delay_save(self._export, delay)

    # ------------------------------------------------------------------ elke regelcyclus
    def weather_entity(self) -> str | None:
        ent = self.c.cfg.get("weather_entity") or WEATHER_DEFAULT
        if self.hass.states.get(ent) is not None:
            return ent
        try:
            ids = self.hass.states.async_entity_ids("weather")
        except AttributeError:
            return None
        return ids[0] if ids else None

    def _sun_wind(self, now: float) -> tuple[float, float]:
        w = self.hass.states.get(self.weather_entity() or "")
        cloud = _f(w.attributes.get("cloud_coverage")) if w else None
        wind = _f(w.attributes.get("wind_speed")) if w else None
        return H.sun_index(now, self.hass.config.latitude, self.hass.config.longitude, cloud), wind or 0.0

    def feed(self, v: dict, d: dict) -> None:
        if not v or not self.c.room_cfgs:
            return
        now = time.time()
        to = self.c._outdoor(v)
        defrost = bool(v.get("defrost"))
        flowing = (_f(v.get("ao_hm_flow")) or 0) > 3 and not defrost
        sun, wind = self._sun_wind(now)
        vals = {"to": to, "p": _f(v.get("ao_pm_w")), "q": _f(v.get("ao_hm_kw")), "f": _f(v.get("f_comp")),
                "defrost": 1.0 if defrost else 0.0, "dhw": 1.0 if d.get("source_support") or d.get("source_hold") else 0.0,
                "silent": 1.0 if v.get("power_mode") == 2 else 0.0, "sun": sun, "wind": wind}
        if flowing:
            vals["ts"] = _f(v.get("t_supply"))
        for key, info in self.c.room_info.items():
            vals["T_" + key] = None if info.get("window") else info.get("current")   # raam open: niet leren
            vals["G_" + key] = info.get("target")
            valve = info.get("valve")
            vals["u_" + key] = 0.0 if valve is None or not flowing else valve / 100
        if d.get("base_curve") is not None:
            vals["curve"] = d["base_curve"] + (d.get("offset") or 0.0)
        vals["steer"] = 1.0 if d.get("v4_steer") else 0.0
        done = self.acc.add(now, vals)
        if done:
            self.samples.add(done)
            self.cop.add_slot(done)
            self.fc.observe(now, to)
            self.save(120)

    # ------------------------------------------------------------------ planning en leren
    async def async_tick(self) -> None:
        if not self.c.room_cfgs or self._busy:
            return
        now = time.time()
        lt = time.localtime(now)
        day = time.strftime("%Y-%m-%d", lt)
        if not self._backfilled:
            self._backfilled = True                       # één poging; mislukt het, dan gewoon live verder leren
            self._busy = True
            self._spawn(self._async_backfill(), "dewarmte_v4_backfill")
            return
        if not self._occ_backfilled and self.c.occ.cfgs:
            self._occ_backfilled = True
            self._busy = True
            self._spawn(self._async_occ_backfill(now - H.KEEP_S, now), "dewarmte_v4_bezetting")
            return
        if not self._gd_backfilled:
            self._gd_backfilled = True
            self._busy = True
            self._spawn(self._async_gd_backfill(now - 400 * 86400, now), "dewarmte_v4_graaddagen")
            return
        if not self._arr_backfilled and self.c._persons and self.c.cfg.get("arrival_learn", True):
            self._arr_backfilled = True
            self._busy = True
            self._spawn(self._async_arr_backfill(now - 56 * 86400, now), "dewarmte_v4_thuiskomst")
            return
        need_fit = (self._last_fit_day != day and (lt.tm_hour, lt.tm_min) >= (FIT_HOUR, FIT_MIN)) or \
            (not any(p.fitted_at for p in self.params.values()) and self.samples.days() >= 2)
        if need_fit:
            self._busy = True
            self._spawn(self._async_fit(day), "dewarmte_v4_leren")
            return
        if now - self._last_plan >= PLAN_EVERY_S or (self.plan is None and now - self._last_plan >= 300):
            self._last_plan = now
            self._busy = True
            self._spawn(self._async_plan(), "dewarmte_v4_plan")

    def _spawn(self, coro, name: str) -> None:
        start = getattr(self.hass, "async_create_background_task", None) or self.hass.async_create_task
        start(self._run(coro), name)

    async def _run(self, coro) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001 - V4 meekijken mag de regeling nooit storen
            _LOGGER.exception("V4: fout (de gewone regeling gaat gewoon door)")
            self.status = "fout, zie logboek"
        finally:
            self._busy = False
            self.c.async_update_listeners()

    async def _async_backfill(self) -> None:
        self.status = "geschiedenis laden"
        reg = er.async_get(self.hass)
        eid = self.c.entry.entry_id

        def own(domain, key):
            return reg.async_get_entity_id(domain, DOMAIN, f"{eid}_{key}")

        ids = {"to": own("sensor", "outdoor"), "ts": own("sensor", "t_supply"), "q": own("sensor", "p_th_ao"),
               "p": own("sensor", "p_el_ao"), "f": own("sensor", "f_comp"), "flow": own("sensor", "flow_ao"),
               "defrost": own("binary_sensor", "defrost"), "support": own("binary_sensor", "source_support"),
               "mode": own("sensor", "power_mode")}
        rooms = [{"key": r.key, "sensor": r.sensor, "opening": r.opening} for r in self.c.room_cfgs]
        from .backfill import async_load
        now = time.time()
        rows = await async_load(self.hass, now - H.KEEP_S, now, ids, rooms, self.weather_entity(),
                                self.hass.config.latitude, self.hass.config.longitude)
        added = self.samples.merge(rows)
        for r in rows:
            self.cop.add_slot(r)
        self._backfilled = True
        self.status = f"geschiedenis geladen ({added} kwartieren)"
        # leren en eerlijk terugkijken op de geladen dagen (zoals elke nacht, maar dan in één keer)
        await self._async_fit(time.strftime("%Y-%m-%d"), walk_forward=True)

    async def _async_occ_backfill(self, start: float, end: float) -> None:
        """Bed- en camerageschiedenis naspelen, zodat het slaapritme meteen geleerd is."""
        occ = self.c.occ
        ents = [e for c in occ.cfgs.values() for e in c.entities]
        if not ents or any(occ.nights.get(k) for k in occ.cfgs):
            return
        from datetime import timezone
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states
        t0 = datetime.fromtimestamp(start, timezone.utc)
        t1 = datetime.fromtimestamp(end, timezone.utc)
        hist = await get_instance(self.hass).async_add_executor_job(
            lambda: get_significant_states(self.hass, t0, t1, ents, None, False, True, False, True))
        events = []
        for eid, states in (hist or {}).items():
            prev = None
            for st in states:
                s = st.state if hasattr(st, "state") else st.get("state")
                if s not in ("on", "off") or s == prev:
                    continue
                t = st.last_changed.timestamp() if hasattr(st, "last_changed") else \
                    datetime.fromisoformat(st["last_changed"]).timestamp()
                events.append((t, eid, s == "on"))
                prev = s
        for t, eid, on in sorted(events):
            for key, cfg in occ.cfgs.items():
                if eid in cfg.entities:
                    occ.event(key, t, on)
        _LOGGER.info("V4: %d bed/camera-gebeurtenissen nagespeeld", len(events))
        self.save(5)

    async def _async_gd_backfill(self, start: float, end: float) -> None:
        """Verbruik en buitentemperatuur per dag uit de langetermijnstatistieken (zo ver als ze teruggaan)."""
        from datetime import timezone
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period
        reg = er.async_get(self.hass)
        eid = self.c.entry.entry_id
        to_id = reg.async_get_entity_id("sensor", DOMAIN, f"{eid}_outdoor")
        el_id = reg.async_get_entity_id("sensor", DOMAIN, f"{eid}_e_ao")
        if not to_id or not el_id:
            return
        t0 = datetime.fromtimestamp(start, timezone.utc)
        t1 = datetime.fromtimestamp(end - end % 86400, timezone.utc)
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, t0, t1, {to_id, el_id}, "day", None, {"mean", "change"})

        def day_of(row):
            st = row["start"]
            ts = st if isinstance(st, (int, float)) else st.timestamp() if hasattr(st, "timestamp") else \
                datetime.fromisoformat(str(st)).timestamp()
            return time.strftime("%Y-%m-%d", time.localtime(ts + 43200))
        to = {day_of(r): r.get("mean") for r in stats.get(to_id, []) if r.get("mean") is not None}
        el = {day_of(r): r.get("change") for r in stats.get(el_id, []) if r.get("change") is not None}
        today = time.strftime("%Y-%m-%d", time.localtime(end))
        n = 0
        for d in sorted(set(to) & set(el)):
            if d < today and 0 <= el[d] < 100:
                self.c.gd.add_day(d, to[d], el[d])
                n += 1
        _LOGGER.info("V4: %d dagen verbruik per graaddag uit de geschiedenis", n)
        self.save(5)

    async def _async_arr_backfill(self, start: float, end: float) -> None:
        """Wanneer kwamen jullie thuis? Uit de geschiedenis van de personen, zodat het ritme meteen bekend is."""
        from datetime import timezone
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states
        from .arrival import Arrivals
        persons = list(self.c._persons)
        if not persons or self.c.arrivals.rec:
            return
        t0 = datetime.fromtimestamp(start, timezone.utc)
        t1 = datetime.fromtimestamp(end, timezone.utc)
        hist = await get_instance(self.hass).async_add_executor_job(
            lambda: get_significant_states(self.hass, t0, t1, persons, None, True, True, False, True))
        events = []
        for eid, states in (hist or {}).items():
            for st in states:
                s = st.state if hasattr(st, "state") else st.get("state")
                t = st.last_changed.timestamp() if hasattr(st, "last_changed") else \
                    datetime.fromisoformat(st["last_changed"]).timestamp()
                events.append((t, eid, s))
        cur: dict[str, str] = {}
        replay = Arrivals()
        for t, eid, s in sorted(events):
            cur[eid] = s
            known = [v for v in cur.values() if v not in ("unavailable", "unknown")]
            if known:
                replay.event(t, any(v == "home" for v in known))
        self.c.arrivals.rec = replay.rec
        _LOGGER.info("V4: %d thuiskomsten geleerd uit de geschiedenis", len(replay.rec))
        self.save(5)

    def preheat_hours(self, targets: dict[str, float | None], now: float) -> float | None:
        """Opwarmtijd (uur) volgens het huismodel tot alle kamers met een hoger thuisdoel warm zijn."""
        if not any(p.fitted_at for p in self.params.values()):
            return None
        c, s = self.c, self.c.settings
        rows = self.samples.rows
        temps = {k: (c.room_info.get(k) or {}).get("current") for k in self.rooms}
        tms = {k: (H._tm_estimate(self.params[k].p, rows, len(rows) - 1, k) if k in self.params and rows else None)
               for k in self.rooms}
        to = c._outdoor(c._last_values) if c._last_values else None
        if to is None and self.forecast:
            to = self.forecast[0].get("to")
        if to is None:
            return None
        curve = min(max(s.curve_start - s.curve_slope * to, s.min_supply), s.max_supply)
        ts = min(curve + 2.0, s.max_supply, 40.0)
        return H.preheat_hours(self.params, temps, tms, targets, to, ts)

    async def _async_fit(self, day: str, walk_forward: bool = False) -> None:
        self.status = "leren"
        rows = list(self.samples.rows)
        rooms = self.rooms
        prev = dict(self.params)

        def job():
            params = {k: prev.get(k) or H.RoomParams() for k in rooms}
            scores = []
            now = time.time()
            nights = []
            if walk_forward and rows:
                t = datetime.fromtimestamp(rows[0]["t"]).replace(hour=FIT_HOUR, minute=FIT_MIN, second=0).timestamp()
                t += 2 * 86400
                while t < now - 86400:
                    nights.append(t)
                    t += 86400
            nights.append(now)
            for night in nights:
                if any(p.fitted_at for p in params.values()):
                    sc = H.score_window(params, rows, rooms, night - 36 * 3600, night - 12 * 3600)
                    if sc:
                        scores.append({"datum": time.strftime("%Y-%m-%d", time.localtime(night)), **sc})
                params = {k: H.fit_room(rows, k, rooms, params[k], night) for k in rooms}
            em = H.fit_emitters(rows, rooms, self.emitters)
            energy = []
            if any(p.fitted_at for p in params.values()):
                for night in nights[-8:]:
                    e = H.replay_day(rows, rooms, params, em, self.cop, night - 27.5 * 3600, night - 3.5 * 3600)
                    if e:
                        energy.append({"datum": time.strftime("%Y-%m-%d", time.localtime(night - 86400)), **e})
            return params, scores, em, energy

        params, scores, em, energy = await self.hass.async_add_executor_job(job)
        have_e = {e["datum"] for e in self.energy}
        self.energy = (self.energy + [e for e in energy if e["datum"] not in have_e])[-60:]
        self.params, self.emitters = params, em
        have = {s["datum"] for s in self.scores}
        self.scores += [s for s in scores if s["datum"] not in have]
        self.scores = self.scores[-60:]
        self.cop.refit()
        self._last_fit_day = day
        self.status = "klaar"
        self.save(5)
        self._last_plan = 0.0                                  # meteen opnieuw plannen met het nieuwe model

    async def _async_forecast(self) -> list[dict]:
        ent = self.weather_entity()
        if not ent:
            return []
        resp = await self.hass.services.async_call("weather", "get_forecasts", {"entity_id": ent, "type": "hourly"},
                                                   blocking=True, return_response=True)
        rows = (resp or {}).get(ent, {}).get("forecast") or []
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        out = []
        for r in rows:
            try:
                t = datetime.fromisoformat(r["datetime"]).timestamp()
            except (KeyError, ValueError):
                continue
            to = _f(r.get("temperature"))
            if to is None:
                continue
            out.append({"t": t, "to_raw": to, "to": to, "wind": _f(r.get("wind_speed")) or 0.0,
                        "sun": H.sun_index(t + 1800, lat, lon, _f(r.get("cloud_coverage")))})
        now = time.time()
        self.fc.record(now, [{"t": r["t"], "to": r["to_raw"]} for r in out])
        for r in out:
            r["to"] = round(self.fc.corrected(r["to_raw"], (r["t"] - now) / 3600), 2)
        return out

    def co2_entity(self) -> str | None:
        ent = self.c.cfg.get("co2_entity") or "sensor.electricity_maps_co2_intensity"
        return ent if self.hass.states.get(ent) is not None else None

    def _price_offset(self, ts: float) -> float:
        """Euro-stand: bij dure stroom mogen kamers zakken zoals bij prijsslim verwarmen (max band_down, nooit onder min=)."""
        if self.objective == H.OBJ_KWH or not self.c.planner.prices:
            return 0.0
        try:
            raw, _why = self.c.planner.raw_offset(ts)
        except Exception:  # noqa: BLE001
            return 0.0
        return min(0.0, raw)                  # alleen zakken; voorverwarmen regelt het plan zelf (bufferen)

    def _targets(self, ts: float) -> dict[str, float | None]:
        c = self.c
        home, vac = c._home(), c.vacation_active(ts)
        off = self._price_offset(ts)
        out = {}
        for cfg in c.room_cfgs:
            if c.rooms_ctl.mode.get(cfg.key, "heat") == "off":
                out[cfg.key] = None
                continue
            try:
                out[cfg.key] = c._room_target(cfg.key, cfg, ts, home, vac, probe=True, probe_offset=off)[0]
            except Exception:  # noqa: BLE001
                out[cfg.key] = None
        return out

    async def _async_plan(self) -> None:
        if not any(p.fitted_at for p in self.params.values()):
            self.status = "nog aan het leren (minimaal 2 dagen meetpunten nodig)"
            return
        fc = await self._async_forecast()
        now = time.time()
        hour0 = int(now // 3600) * 3600                  # altijd vanaf het lopende uur (dat moet het plan dekken)
        hours = [r for r in fc if r["t"] >= hour0][:24]
        if hours and hours[0]["t"] > hour0:
            hours = [{**hours[0], "t": hour0}] + hours[:23]
        if len(hours) < 12:
            self.status = "geen weersverwachting"
            return
        self.forecast = hours
        c, s = self.c, self.c.settings
        rows = self.samples.rows
        temps = {k: (c.room_info.get(k) or {}).get("current") for k in self.rooms}
        last = rows[-1] if rows else {}
        for k in self.rooms:                          # net opgestart of sensor even stil: laatste kwartierwaarde
            if temps[k] is None:
                temps[k] = last.get("T_" + k)
        if sum(1 for t in temps.values() if t is not None) < len(self.rooms):
            self.status = "wachten op alle kamertemperaturen"
            self._last_plan = now - PLAN_EVERY_S + 120
            return
        tms = {}
        for k in self.rooms:
            p = self.params.get(k)
            tms[k] = H._tm_estimate(p.p, rows, len(rows) - 1, k) if p and rows else None
        off = getattr(c.engine, "offset", 0.0) or 0.0
        co2_st = self.hass.states.get(self.co2_entity() or "")
        co2 = _f(co2_st.state) if co2_st is not None else None
        curve = [round(min(max(s.curve_start - s.curve_slope * h["to"] + off, s.min_supply), s.max_supply) * 2) / 2
                 for h in hours]
        pi = H.PlanInput(now=now, rooms=self.rooms, names={r.key: r.name for r in c.room_cfgs}, temps=temps,
                         tms=tms, params=self.params, emitters=self.emitters,
                         targets=[self._targets(h["t"] + 1800) for h in hours], hours=hours, curve=curve,
                         min_supply=s.min_supply, max_supply=min(s.max_supply, 40.0), silent=True,
                         caps={k: c.planner.s.room_max for k in self.rooms if k in c.planner.capped},
                         soft={k for k in self.rooms if k in c.trv_rooms},
                         prices=[c.planner._mean(h["t"], h["t"] + 3600) for h in hours],
                         co2=[co2] * len(hours), objective=self.objective,
                         block_price=c._block_limit(now), block_floor=s.block_floor)  # noqa: SLF001
        res = await self.hass.async_add_executor_job(H.make_plan, pi, self.cop)
        self.plan = {"pi": pi, "res": res, "t": now, "uitleg": H.explain(pi, res, self.cop)}
        self.status = "klaar"

    # ------------------------------------------------------------------ sturen (punt 2)
    async def async_set_objective(self, obj: str) -> None:
        if obj in H.OBJECTIVES:
            self.objective = obj
            self._last_plan = 0.0              # meteen opnieuw plannen
            self.save(1)
            self.c.async_update_listeners()

    async def async_set_steer(self, on: bool) -> None:
        self.steer_on = on
        self.fallback_until, self.fallback_why = 0.0, None
        self.save(1)
        self.c.async_update_listeners()

    def relearn(self, key: str, since: float) -> None:
        """Huismodel van één kamer vergeten: beginwaarden, en de oude meetpunten van die kamer niet meer gebruiken."""
        self.params[key] = H.RoomParams()
        for r in self.samples.rows:
            if r["t"] < since:
                r.pop("T_" + key, None)
                r.pop("u_" + key, None)

    LEAK_D = -0.08          # vaste winst (K/u) onder deze waarde: kamer verliest structureel warmte

    def leak_problems(self) -> list[str]:
        """Kamers die volgens het huismodel structureel warmte verliezen (raam open of op een kier?)."""
        names = {r.key: r.name for r in self.c.room_cfgs}
        out = []
        for k, p in self.params.items():
            if p.fitted_at and k in names and p.named()["d"] < self.LEAK_D:
                out.append(f"{names[k]} verliest structureel warmte (vaste winst {p.named()['d']:+.2f} K/u): "
                           "raam open of op een kier? Daarna 'Kamermodel opnieuw leren'.")
        return out

    def heating_at(self, t: float) -> bool | None:
        """Stookt de warmtepomp volgens het plan in het uur van t? None = geen plan voor dat uur."""
        if not self.plan:
            return None
        pi, res = self.plan["pi"], self.plan["res"]
        for j, h in enumerate(pi.hours):
            if h["t"] <= t < h["t"] + 3600:
                return res["supply"][j] is not None and res["plan"].heat_h[j] > 0
        return None

    def _hour_index(self, now: float) -> int | None:
        if not self.plan:
            return None
        for j, h in enumerate(self.plan["pi"].hours):
            if h["t"] <= now < h["t"] + 3600:
                return j
        return None

    def _expected(self, key: str, now: float) -> float | None:
        """Wat het plan voor nu voorspelde (lineair tussen de uureinden)."""
        pi, res = self.plan["pi"], self.plan["res"]
        temps = res["plan"].temps.get(key)
        j = self._hour_index(now)
        if not temps or j is None:
            return None
        start = pi.temps.get(key) if j == 0 else temps[j - 1]
        if start is None:
            return None
        h0 = pi.hours[j]["t"]
        if j == 0 and pi.now > h0:
            h0 = pi.now
        f = min(1.0, max(0.0, (now - h0) / max(60.0, pi.hours[j]["t"] + 3600 - h0)))
        return start + f * (temps[j] - start)

    def steer_check(self, now: float | None = None) -> tuple[bool, str]:
        """Mag het plan nu sturen? Zo niet: waarom (vangnet)."""
        now = time.time() if now is None else now
        if not self.steer_on:
            return False, "schakelaar uit"
        ok, why = self.reliable()
        if not ok:
            return False, "nog niet betrouwbaar: " + why
        if now < self.fallback_until:
            return False, f"vangnet tot {time.strftime('%H:%M', time.localtime(self.fallback_until))}: {self.fallback_why}"
        if not self.plan or now - self.plan["t"] > 2 * 3600:
            return False, "geen vers plan (ouder dan 2 uur)"
        if self._hour_index(now) is None:
            return False, "plan dekt dit uur niet"
        for cfg in self.c.room_cfgs:
            info = self.c.room_info.get(cfg.key) or {}
            cur, tgt = info.get("current"), info.get("target")
            if cur is None or tgt is None:
                continue
            if tgt - cur > H.DEFICIT_MAX + 0.05 and self.plan["pi"].temps.get(cfg.key) is not None and \
                    tgt - cur > (self.plan["pi"].targets[0].get(cfg.key) or tgt) - self.plan["pi"].temps[cfg.key] + 0.05:
                return self._trip(now, f"{cfg.name} {tgt - cur:.1f} K onder doel")
            exp = self._expected(cfg.key, now)
            if exp is not None and exp - cur > 0.3:
                return self._trip(now, f"{cfg.name} {exp - cur:.1f} K kouder dan voorspeld")
        return True, "plan stuurt"

    def _trip(self, now: float, why: str) -> tuple[bool, str]:
        self.fallback_until, self.fallback_why = now + 3600, why
        self._last_plan = 0.0                  # meteen opnieuw plannen vanaf de werkelijke temperaturen
        _LOGGER.info("V4: vangnet, gewone regeling neemt over (%s)", why)
        return False, "vangnet: " + why

    def steer_now(self) -> dict | None:
        ok, _why = self.steer_check()
        if not ok:
            return None
        j = self._hour_index(time.time())
        res = self.plan["res"]
        ts = res["supply"][j]
        return {"on": ts is not None, "supply": ts, "charge": (res.get("charge") or [H.CHARGE_K] * 24)[j]}

    def charge_now(self) -> float | None:
        st = self.steer_now()
        if st is None:
            return None
        return st["charge"] if st["on"] else 0.0

    # ------------------------------------------------------------------ voor sensoren
    def reliable(self) -> tuple[bool, str]:
        last = self.scores[-H.GATE_DAYS:]
        if len(last) < H.GATE_DAYS:
            return False, f"{len(last)} van {H.GATE_DAYS} dagen gescoord"
        ok = True
        parts = []
        for lead in ("4u", "12u"):
            m = [x[lead]["model"] for x in last if lead in x]
            p = [x[lead]["blijft_gelijk"] for x in last if lead in x]
            if len(m) < H.GATE_DAYS:
                return False, f"te weinig scores op {lead}"
            mm, pp = sum(m) / len(m), sum(p) / len(p)
            parts.append(f"{lead}: {mm:.2f} tegen {pp:.2f} K")
            ok = ok and mm <= pp
        return ok, ("beter" if ok else "nog niet beter") + " dan 'blijft gelijk' (" + ", ".join(parts) + ")"

    def plan_state(self) -> str:
        if not self.plan:
            return self.status[:255]
        supply = self.plan["res"]["supply"]
        heat = self.plan["res"]["plan"].heat_h
        return "uit" if supply[0] is None or heat[0] <= 0 else f"{supply[0]:g} °C"

    def plan_attrs(self) -> dict:
        ok, why = self.reliable()
        steer, steer_why = self.steer_check()
        base = {"status": self.status, "stuurt": steer, "sturen": steer_why, "betrouwbaar": ok,
                "betrouwbaarheid": why, "uitleg": None, "doel": None, "uren": [], "co2_kg_plan": None,
                "co2_kg_huidige_regeling": None}
        if not self.plan:
            return base
        pi, res = self.plan["pi"], self.plan["res"]
        plan, cur = res["plan"], res["base"]
        hours = []
        for j, h in enumerate(pi.hours):
            hours.append({"tijd": time.strftime("%H:%M", time.localtime(h["t"])),
                          "aanvoer": res["supply"][j] if plan.heat_h[j] > 0 else None,
                          "buffer": (res.get("charge") or [H.CHARGE_K] * 24)[j] > H.CHARGE_K,
                          "buiten": round(h["to"], 1), "zon": h.get("sun"),
                          "kwh": plan.el_h[j], "kwh_huidig": cur.el_h[j],
                          "prijs": None if not pi.prices or pi.prices[j] is None else round(pi.prices[j], 3),
                          "cop": None if res["supply"][j] is None else round(self.cop.cop(h["to"], res["supply"][j]), 2),
                          "tapwater_gunstig": any(abs(t - h["t"]) < 60 for t in self.c.dhw_eff_hours)})
        pct = None if cur.kwh_el <= 0 else round((cur.kwh_el - plan.kwh_el) / cur.kwh_el * 100)
        return {**base, "uitleg": self.plan["uitleg"], "berekend": time.strftime("%H:%M", time.localtime(self.plan["t"])),
                "doel": H.OBJECTIVES.get(pi.objective, pi.objective),
                "kwh_plan": plan.kwh_el, "kwh_huidige_regeling": cur.kwh_el, "besparing_pct": pct,
                "eur_plan": plan.eur, "eur_huidige_regeling": cur.eur,
                "co2_kg_plan": plan.co2_kg, "co2_kg_huidige_regeling": cur.co2_kg,
                "warmte_kwh_plan": plan.kwh_th, "warmte_kwh_huidig": cur.kwh_th, "uren": hours,
                "tapwater": self.c.dhw_eff,
                "kamers": {pi.names.get(k, k): {"verwacht": v, "max_tekort": plan.worst.get(k)}
                           for k, v in plan.temps.items()}}

    def room_forecast(self, key: str, lead_h: int = 4) -> float | None:
        if not self.plan:
            return None
        temps = self.plan["res"]["plan"].temps.get(key) or []
        return temps[lead_h - 1] if len(temps) >= lead_h else None

    def room_forecast_attrs(self, key: str) -> dict:
        if not self.plan:
            return {}
        pi = self.plan["pi"]
        temps = self.plan["res"]["plan"].temps.get(key) or []
        tg = [t.get(key) for t in pi.targets]
        return {"verwachting": [{"tijd": time.strftime("%H:%M", time.localtime(h["t"] + 3600)), "temp": x, "doel": g}
                                for h, x, g in zip(pi.hours, temps, tg)]}

    def accuracy_state(self) -> float | None:
        return self.scores[-1]["4u"]["model"] if self.scores and "4u" in self.scores[-1] else None

    def accuracy_attrs(self) -> dict:
        ok, why = self.reliable()
        last = self.scores[-H.GATE_DAYS:]
        avg = {}
        for lead in ("1u", "4u", "12u"):
            m = [x[lead]["model"] for x in last if lead in x]
            p = [x[lead]["blijft_gelijk"] for x in last if lead in x]
            if m:
                avg[lead] = {"model": round(sum(m) / len(m), 2), "blijft_gelijk": round(sum(p) / len(p), 2)}
        return {"betrouwbaar": ok, "uitleg": why, "gemiddelde_7_dagen": avg, "energie_per_dag": self.energy[-14:],
                "per_dag": [{"datum": x["datum"], **{k: {"model": v["model"], "blijft_gelijk": v["blijft_gelijk"]}
                                                     for k, v in x.items() if k != "datum"}} for x in self.scores[-14:]],
                "weersverwachting_afwijking": {"gem_afwijking_K": self.fc.bias, "gem_fout_K": self.fc.mae},
                "dagen_meetpunten": round(self.samples.days(), 1)}

    def cop_state(self) -> float | None:
        to = self.c._outdoor(self.c._last_values) if self.c._last_values else None
        ts = self.c._last_decision.get("supply_target") if self.c._last_decision else None
        if to is None or ts is None:
            return None
        return round(self.cop.cop(to, ts, True), 2)

    def cop_attrs(self) -> dict:
        c0, c1, c2, c3 = self.cop.coef
        return {"per_graad_aanvoer_lager": f"+{(1 - pow(2.718281828, c1)) * 100:.1f} % COP",
                "per_graad_buiten_warmer": f"+{(pow(2.718281828, c2) - 1) * 100:.1f} % COP",
                "stil_tegen_normaal": f"+{(pow(2.718281828, c3) - 1) * 100:.0f} % COP",
                "voorbeeld": {f"buiten {to} / aanvoer {ts}": round(self.cop.cop(to, ts, True), 2)
                              for to in (-5, 0, 5, 10) for ts in (28, 32, 36)},
                "gemeten": self.cop.table()}

    def model_attrs(self) -> dict:
        names = {r.key: r.name for r in self.c.room_cfgs}
        out = {}
        for k, p in self.params.items():
            n = p.named()
            out[names.get(k, k)] = {
                "afgifte_radiator": n["a"], "verlies_naar_buiten": n["b"], "uitwisseling_andere_kamers": n["c"],
                "zon": n["s"], "vaste_winst": n["d"], "koppeling_massa": n["km"], "traagheid_massa_uur": round(n["tau"], 1),
                "radiator_kw_per_K": self.emitters.get(k), "fitfout_4u_K": p.fit_err,
                "geleerd_op": None if not p.fitted_at else time.strftime("%d-%m %H:%M", time.localtime(p.fitted_at))}
        occ = {names.get(k, k): v for k, v in self.c.occ.summary().items()}
        return {"status": self.status, "dagen_meetpunten": round(self.samples.days(), 1), "kamers": out,
                "bezetting": occ}
