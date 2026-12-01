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

    def _export(self) -> dict:
        return {"samples": self.samples.export(), "params": {k: p.export() for k, p in self.params.items()},
                "emitters": self.emitters, "cop": self.cop.export(), "fc": self.fc.export(),
                "scores": self.scores[-60:], "last_fit_day": self._last_fit_day, "backfilled": self._backfilled}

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
                "defrost": 1.0 if defrost else 0.0, "dhw": 1.0 if d.get("source_support") else 0.0,
                "silent": 1.0 if v.get("power_mode") == 2 else 0.0, "sun": sun, "wind": wind}
        if flowing:
            vals["ts"] = _f(v.get("t_supply"))
        for key, info in self.c.room_info.items():
            vals["T_" + key] = info.get("current")
            valve = info.get("valve")
            vals["u_" + key] = 0.0 if valve is None or not flowing else valve / 100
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
            return params, scores, em

        params, scores, em = await self.hass.async_add_executor_job(job)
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

    def _targets(self, ts: float) -> dict[str, float | None]:
        c = self.c
        home, vac = c._home(), c.vacation_active(ts)
        out = {}
        for cfg in c.room_cfgs:
            if c.rooms_ctl.mode.get(cfg.key, "heat") == "off":
                out[cfg.key] = None
                continue
            try:
                out[cfg.key] = c._room_target(cfg.key, cfg, ts, home, vac, probe=True)[0]
            except Exception:  # noqa: BLE001
                out[cfg.key] = None
        return out

    async def _async_plan(self) -> None:
        if not any(p.fitted_at for p in self.params.values()):
            self.status = "nog aan het leren (minimaal 2 dagen meetpunten nodig)"
            return
        fc = await self._async_forecast()
        now = time.time()
        hour0 = (int(now // 3600) + 1) * 3600 if now % 3600 > 1800 else int(now // 3600) * 3600
        hours = [r for r in fc if r["t"] >= hour0][:24]
        if len(hours) < 12:
            self.status = "geen weersverwachting"
            return
        self.forecast = hours
        c, s = self.c, self.c.settings
        temps = {k: i.get("current") for k, i in c.room_info.items()}
        rows = self.samples.rows
        tms = {}
        for k in self.rooms:
            p = self.params.get(k)
            tms[k] = H._tm_estimate(p.p, rows, len(rows) - 1, k) if p and rows else None
        off = getattr(c.engine, "offset", 0.0) or 0.0
        curve = [round(min(max(s.curve_start - s.curve_slope * h["to"] + off, s.min_supply), s.max_supply) * 2) / 2
                 for h in hours]
        pi = H.PlanInput(now=now, rooms=self.rooms, names={r.key: r.name for r in c.room_cfgs}, temps=temps,
                         tms=tms, params=self.params, emitters=self.emitters,
                         targets=[self._targets(h["t"] + 1800) for h in hours], hours=hours, curve=curve,
                         min_supply=s.min_supply, max_supply=min(s.max_supply, 40.0), silent=True)
        res = await self.hass.async_add_executor_job(H.make_plan, pi, self.cop)
        self.plan = {"pi": pi, "res": res, "t": now, "uitleg": H.explain(pi, res, self.cop)}
        self.status = "klaar"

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
        base = {"status": self.status, "stuurt": False, "betrouwbaar": ok, "betrouwbaarheid": why}
        if not self.plan:
            return base
        pi, res = self.plan["pi"], self.plan["res"]
        plan, cur = res["plan"], res["base"]
        hours = []
        for j, h in enumerate(pi.hours):
            hours.append({"tijd": time.strftime("%H:%M", time.localtime(h["t"])),
                          "aanvoer": res["supply"][j] if plan.heat_h[j] > 0 else None,
                          "buiten": round(h["to"], 1), "zon": h.get("sun"),
                          "kwh": plan.el_h[j], "kwh_huidig": cur.el_h[j],
                          "cop": None if res["supply"][j] is None else round(self.cop.cop(h["to"], res["supply"][j]), 2)})
        pct = None if cur.kwh_el <= 0 else round((cur.kwh_el - plan.kwh_el) / cur.kwh_el * 100)
        return {**base, "uitleg": self.plan["uitleg"], "berekend": time.strftime("%H:%M", time.localtime(self.plan["t"])),
                "kwh_plan": plan.kwh_el, "kwh_huidige_regeling": cur.kwh_el, "besparing_pct": pct,
                "warmte_kwh_plan": plan.kwh_th, "warmte_kwh_huidig": cur.kwh_th, "uren": hours,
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
        return {"betrouwbaar": ok, "uitleg": why, "gemiddelde_7_dagen": avg,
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
        return {"status": self.status, "dagen_meetpunten": round(self.samples.days(), 1), "kamers": out}
