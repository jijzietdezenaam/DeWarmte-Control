"""Regel-engine (puur Python, geen Home Assistant-afhankelijkheden).

De engine besluit alleen; de coördinator voert 'planned_writes' uit via
writes.WriteGuard (allowlist, budget) als de regeling actief is.
"""
from __future__ import annotations

import math
from collections import Counter, deque
from dataclasses import dataclass, field, fields

SILENT, NORMAL, BOOST = 2, 0, 1            # waarden van register 775
_VAL = [SILENT, NORMAL, BOOST]             # oplopend vermogen
_IDX = {v: i for i, v in enumerate(_VAL)}
MODE_NAMES = {SILENT: "Stil", NORMAL: "Normaal", BOOST: "Boost"}


@dataclass
class Settings:
    setpoint_basis: str = "supply"         # "supply" of "return"; zie README
    # stooklijn (31 - 0,5 x buiten) + feedforward bij preset-stappen + trage klepbijsturing + geleerde offset
    curve_start: float = 31.0
    curve_slope: float = 0.5
    min_supply: float = 25.0
    max_supply: float = 45.0
    heating_stop_outdoor: float = 18.0
    heating_start_outdoor: float = 16.0
    keep_on_below: float = 10.0            # basislast: hal/toilet/bijkeuken hebben geen TRV
    price_block: float = 0.50              # stroom (€/kWh) vanaf deze prijs: niet stoken, ook als er iemand thuis is
    block_share: float = 0.25              # niemand thuis: ook niet stoken in dit deel duurste uren van het etmaal
    block_floor: float = 16.0              # ... tenzij een kamer onder deze temperatuur komt
    # trage bijsturing op de klepstand (vervangt de directe kamerboost)
    trim_interval_min: float = 30.0
    trim_step: float = 0.5
    trim_min: float = -3.0
    trim_max: float = 4.0
    valve_high: float = 90.0               # meest open klep gemiddeld ≥ dit en echt tekort: aanvoer omhoog
    valve_low: float = 60.0                # meest open klep gemiddeld ≤ dit en geen tekort: aanvoer omlaag
    trim_deficit_up: float = 0.3
    trim_down_k: float = -0.1              # alle kamers op of boven doel: omlaag, ook als kleppen (doorladen) open staan
    trim_freeze_min: float = 240.0         # na een doelwijziging (preset) niet omhoog bijsturen (omlaag wel)
    # preset-stappen (prijs/nachtverlaging): aanvoer meteen een stukje mee
    ff_k: float = 0.5                      # K aanvoer per K kamerdoel boven/onder het gebruikelijke doel
    ff_max: float = 2.0
    # kamers die meten met de sensor in de TRV (op de convector): trager en minder zwaar meetellen
    trv_filter_min: float = 30.0
    good_filter_min: float = 5.0
    trv_weight: float = 0.5
    # vraagdetectie
    room_valve_on: float = 10.0
    room_valve_off: float = 3.0
    room_above_k: float = 0.2               # kamer zoveel boven doel: telt niet als warmtevraag, ook niet met open klep
    room_deficit_on: float = 0.4
    room_deficit_off: float = 0.1
    # gebundelde warmtevraag: starten pas bij dit tekort; draait hij, dan laden alle kamers door tot doel + charge_k
    demand_start_k: float = 0.5
    charge_k: float = 0.5
    demand_on_delay_s: float = 120.0
    demand_off_delay_s: float = 300.0
    # aan/uit
    min_on_min: float = 30.0
    startup_grace_min: float = 15.0      # na herstart niet meteen uitzetten
    min_off_min: float = 10.0
    unit_off_delay_min: float = 45.0
    # vermogensmodus: boven silent_above altijd Stil; eronder zelf opschalen
    silent_above: float = 3.0
    silent_release: float = 2.0
    normal_when_cold: float = 1.0          # 1 = onder silent_release minimaal Normaal (niet eerst Stil)
    normal_floor_below: float = -9.0
    shortfall_normal_k: float = 2.0
    ramp_grace_min: float = 20.0           # aanvoer na start/ontdooien eerst laten oplopen voor het opschalen telt
    shortfall_normal_min: float = 10.0
    shortfall_boost_k: float = 3.0
    shortfall_boost_min: float = 15.0
    deescalate_k: float = 0.5
    boost_room_k: float = 1.5               # Boost alleen als een kamer zoveel onder het gewone doel zit
    boost_room_min: float = 120.0           # en dat zo lang al
    deescalate_min: float = 20.0
    mode_hold_min: float = 20.0
    # leren: de offset neemt langdurige bijsturing over (symmetrisch, traag, begrensd)
    offset_step: float = 0.5
    offset_limit: float = 2.0
    offset_interval_h: float = 6.0
    offset_trigger: float = 1.0
    # tapwater
    dhw_floor: float = 45.0
    dhw_max: float = 60.0
    dhw_max_negative: float = 70.0
    price_cheap: float = 0.20
    price_normal: float = 0.26
    price_expensive: float = 0.30
    dhw_temp_cheap: float = 60.0
    dhw_temp_normal: float = 55.0
    dhw_temp_mid: float = 50.0
    dhw_hold_min: float = 30.0
    dhw_rank_max: float = 0.10
    dhw_rank_mid: float = 0.25
    dhw_source_min: float = 18.0
    dhw_source_supply: float = 30.0
    dhw_power_on_w: float = 100.0
    dhw_ride: float = 1.0                  # 1 = tapwater alleen boven minimum opwarmen tijdens een stookbeurt (stookseizoen)
    dhw_ride_min: float = 10.0             # zo lang moet de compressor al draaien (kring is dan warm)
    dhw_ride_lift: float = 5.0             # buiten de gunstige uren: zoveel boven minimum, als de boiler toch bijna moet
    dhw_ride_rank: float = 0.75            # ... maar niet in het duurste kwart van het etmaal
    dhw_ride_start_min: float = 30.0       # start Pomp T niet binnen deze tijd: setpoint terug
    dhw_hold_max_min: float = 120.0        # buitenunit zo lang laten doordraaien als bron voor een lopende tapwaterbeurt
    dhw_pause_wait_min: float = 20.0       # tapwater niet ophogen zolang de warmtepomp in zijn herstartpauze staat
    legionella_temp: float = 60.0
    legionella_warn_days: float = 14.0
    dhw_usage_temp: float = 50.0          # boiler boven minimaal op een geleerd tapmoment (0 = uit)
    legionella_auto_days: float = 7.0      # automatische desinfectie na zoveel dagen zonder ≥ 60 °C (0 = uit)
    vacation_dhw: float = 45.0             # tapwatersetpoint tijdens vakantiemodus (°C)
    vacation_base_below: float = 3.0       # basislast tijdens vakantiemodus alleen onder deze buitentemperatuur (vorst)

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        known = {f.name: f.type for f in fields(cls)}
        kwargs = {}
        for key, value in (data or {}).items():
            if key in known and value is not None:
                kwargs[key] = str(value) if key == "setpoint_basis" else float(value)
        return cls(**kwargs)


@dataclass
class Room:
    name: str
    available: bool = True
    hvac_mode: str | None = None
    current: float | None = None
    target: float | None = None
    valve: float | None = None             # 0..100 %
    trv_sensor: bool = False               # meet met de sensor in de TRV (op de convector)

    @property
    def valid(self) -> bool:
        return bool(self.available and self.hvac_mode not in (None, "off")
                    and self.current is not None and self.target is not None and self.target >= 5)

    @property
    def deficit(self) -> float:
        return (self.target - self.current) if self.valid else 0.0


@dataclass
class Inputs:
    now: float                              # monotonic seconden
    wall: float                             # epoch seconden
    outdoor: float | None = None
    rooms: list[Room] = field(default_factory=list)
    f_comp: float | None = None
    t_supply: float | None = None
    t_return: float | None = None
    fault: bool | None = None
    defrost: bool | None = None
    set_769: float | None = None
    on_773: float | None = None
    power_775: float | None = None
    dhw_top: float | None = None
    dhw_bottom: float | None = None
    pt_restart_diff: float | None = None    # Pomp T start als de boiler onder zoveel K onder het setpoint zit
    dhw_set: float | None = None
    t_source_in: float | None = None
    pomp_t_power_w: float | None = None
    disinfection: float | None = None
    price: float | None = None
    price_level: str | None = None
    price_rank: float | None = None         # 0 = goedkoopste moment komend etmaal, 1 = duurste (planner)
    dhw_eff: bool = False                   # price_rank is prijs ÷ COP Pomp T (V4 punt 9)
    plan_offset: float | None = None        # prijs-offset van de kamerdoelen (planner)
    dhw_need: float | None = None          # minimaal tapwatersetpoint voor een geleerd tapmoment
    dhw_need_reason: str = ""
    vacation: bool = False                  # vakantiemodus actief: vast tapwatersetpoint, geen tapmomenten
    supply_model: float | None = None       # aanvoer volgens het geleerde kamermodel (kamerregeling)
    supply_weight: float = 0.0              # 0..1: hoeveel het kamermodel meetelt t.o.v. de stooklijn
    price_supply_lift: float = 0.0          # K aanvoer die alleen door voorverwarmen op prijs komt
    block_limit: float | None = None        # niet-stoken-grens van nu (duurste uren / aanwezigheid), alleen
    block_given: bool = False               # ... als block_given (anders vaste grens price_block)
    critical_ok: bool = False
    plan_on: bool | None = None             # V4-plan stuurt: pomp aan/uit dit uur (None = gewone regeling)
    plan_supply: float | None = None        # V4-plan stuurt: aanvoertemperatuur dit uur


class Engine:
    def __init__(self, settings: Settings, state: dict | None = None) -> None:
        self.s = settings
        st = state or {}
        fresh = st.get("v") != 5               # 3.8.9: in de ochtend opgelopen bijsturing/offset niet overnemen
        self.offset = 0.0 if fresh else float(st.get("offset", 0.0))
        self.trim = 0.0 if fresh else float(st.get("trim", 0.0))
        self._refs: dict[str, deque] = {k: deque(v, maxlen=144) for k, v in (st.get("refs") or {}).items()}
        self._ref_t: float | None = None
        self._ema: dict[str, float] = {}
        self._prev_target: dict[str, float] = {}
        self._target_changed: float | None = None
        self._last_now: float | None = None
        self._acc_t0: float | None = None
        self._acc_valve: list[float] = []
        self._off_t0: float | None = None
        self._off_sum = 0.0
        self._off_n = 0
        self.trim_reason = "start"
        self.last_hot: float | None = st.get("last_hot")
        self.demand = False
        self.season = True
        self.cold: bool | None = None          # None = nog niet bepaald (eerste meting beslist)
        self._idx = 0
        self._t: dict[str, float] = {}
        self._call_since: float | None = None
        self._idle_since: float | None = None
        self._no_want_since: float | None = None
        self._offset_changed: float | None = None
        self._mode_changed: float | None = None
        self._unit_edge: float | None = None
        self._run_since: float | None = None      # compressor draait sinds
        self._t0: float | None = None             # eerste stap na (her)start
        self._defrost_end: float | None = None    # laatste moment dat ontdooien actief was
        self._last_on: float | None = None
        self._dhw_target: float | None = None
        self._dhw_changed: float | None = None
        self._comp_stop: float | None = None      # compressor laatst gestopt (voor de tapwater-wachttijd)
        self._f_prev: float | None = None
        self._ride: dict | None = None            # tapwaterbeurt die meelift op een stookbeurt
        self._hold_since: float | None = None     # buitenunit draait alleen nog door als bron voor Pomp T
        self._ran_edge = False                    # compressor heeft gedraaid sinds de unit is aangezet

    def export_state(self) -> dict:
        return {"v": 5, "offset": self.offset, "trim": self.trim, "last_hot": self.last_hot,
                "refs": {k: list(v) for k, v in self._refs.items()}}

    def _held(self, key: str, cond: bool, now: float, minutes: float) -> bool:
        if not cond:
            self._t.pop(key, None)
            return False
        t0 = self._t.setdefault(key, now)
        return now - t0 >= minutes * 60

    # ------------------------------------------------------------------ hoofdfunctie
    def update(self, inp: Inputs) -> dict:
        s, now = self.s, inp.now
        notes: list[str] = []
        ta = inp.outdoor
        if ta is None:
            notes.append("buitentemperatuur onbekend: curve rekent met 5 °C")
        if ta is not None:
            if ta >= s.heating_stop_outdoor:
                self.season = False
            elif ta <= s.heating_start_outdoor:
                self.season = True

        valid = [r for r in inp.rooms if r.valid]
        lim = self._block_lim(inp)
        if inp.price is not None and lim is not None and inp.price >= lim:
            notes.append(f"stroom € {inp.price:.2f} ≥ € {lim:.2f}: niet stoken"
                         f" (tenzij een kamer onder {s.block_floor:g} °C), tapwater alleen onder 40 °C")
        if not valid:
            notes.append("geen kamer met geldige temperatuur/doel")
        dt = 0.0 if self._last_now is None else max(0.0, now - self._last_now)
        self._last_now = now
        eff = self._filter(valid, dt, now)
        valves = [r.valve for r in valid if r.valve is not None]
        # gebundelde warmtevraag: pas starten als een kamer demand_start_k onder doel zit (met open klep);
        # draait hij, dan blijft hij aan zolang een kamer met open klep nog onder doel + charge_k zit
        deficits = list(eff.values())
        dv = [(eff.get(r.name, 0.0), r.valve) for r in valid]
        calling = any(d >= s.demand_start_k - 0.05 and (v is None or v >= s.room_valve_on) for d, v in dv)
        holding = any((d > s.room_deficit_off) if v is None else (v > s.room_valve_off and d > -s.charge_k + 0.05)
                      for d, v in dv)
        self._update_demand(calling, holding, now)
        worst = max(deficits, default=0.0)
        level = (sum(valves) / len(valves)) if valves else None
        ff = self._feedforward(valid, now)
        if inp.plan_offset is not None:       # planner stuurt de kamers: aanvoer gaat direct mee
            ff = max(-s.ff_max, min(s.ff_max, s.ff_k * inp.plan_offset))
            inp.price_supply_lift = max(inp.price_supply_lift or 0.0, ff)

        # tapwater / bronondersteuning Pomp T
        source_support = bool(
            inp.pomp_t_power_w is not None and inp.pomp_t_power_w >= s.dhw_power_on_w
            and inp.t_source_in is not None and inp.t_source_in < s.dhw_source_min)
        dhw = self._dhw(inp, now)

        # aanvoersetpoint
        ta_eff = ta if ta is not None else 5.0
        curve = s.curve_start - s.curve_slope * ta_eff
        base = curve
        w = max(0.0, min(1.0, inp.supply_weight))
        if inp.supply_model is not None and w > 0:
            base = curve + w * (inp.supply_model - curve)       # geleerd kamermodel neemt de stooklijn geleidelijk over
        base_load = self.season and ta_eff < (s.vacation_base_below if inp.vacation else s.keep_on_below)
        steer = inp.plan_on is not None
        lim = self._block_lim(inp)
        block = inp.price is not None and lim is not None and inp.price >= lim
        block_cold = [r.name for r in valid if r.current is not None and r.current < s.block_floor]
        if steer:
            # V4-plan stuurt: aan/uit en aanvoer komen uit het plan; bijsturing en offset leren dan niet mee
            want = (self.season and (bool(inp.plan_on) or base_load)) or source_support
        else:
            want = (self.season and (self.demand or base_load)) or source_support
        if block and not block_cold and not source_support:
            want = False                               # dure stroom: niet stoken
        self._trim_update(valves, worst, now, want and self.season and not steer)
        self._learn(now, want and self.season and not steer)
        self._track_run(inp, now)                      # eerst looptijd bijwerken, dan beslissen
        # Pomp T is bezig en de kamers zijn klaar: laat de buitenunit doordraaien als bron. Anders stopt hij, koelt
        # Pomp T de kring af en moet de unit even later apart weer aan.
        source_hold = self._source_hold(inp, want, block, now)
        boost = ff + self.trim
        target: float | None = None
        if source_hold:
            want = True
            target = s.dhw_source_supply if inp.set_769 is None else min(inp.set_769, s.dhw_source_supply)
            target = round(min(max(target, s.min_supply), s.max_supply), 1)
        elif want and steer:
            target = inp.plan_supply if inp.plan_supply is not None and inp.plan_on else base + self.offset
            if source_support:
                target = max(target, s.dhw_source_supply)
            target = round(min(max(target, s.min_supply), s.max_supply), 1)
        elif want:
            target = base + boost + self.offset
            if block and block_cold:
                target = base + self.offset            # dure stroom en een kamer te koud: zo laag mogelijk
            if source_support:
                target = max(target, s.dhw_source_supply)
            target = round(min(max(target, s.min_supply), s.max_supply), 1)
        elif self.season and inp.on_773:
            # geen vraag maar de unit draait nog uit (minimale looptijd/herstart): niet op een oud, hoog setpoint
            target = round(min(max(base + self.offset, s.min_supply), s.max_supply), 1)
        keep = None if block and not block_cold else self._run_keep(inp, now)
        run_keep = target is not None and keep is not None and keep > target
        if run_keep:
            target = keep

        # aan/uit met vertragingen
        if self._t0 is None:
            self._t0 = now
        if want:
            self._no_want_since = None
            desired_on: bool | None = True
        else:
            if self._no_want_since is None:
                self._no_want_since = now
            # uit zodra de compressor zijn minimale looptijd heeft gehad (niet: een vaste wachttijd na de vraag);
            # niet vlak na een (her)start: dan zijn kamers en kleppen nog niet allemaal ingelezen
            ran = 0.0 if self._run_since is None else now - self._run_since
            if now - self._t0 < s.startup_grace_min * 60:
                desired_on = None
            elif self._run_since is None or ran >= s.min_on_min * 60:
                desired_on = False
            else:
                desired_on = None
        if inp.on_773 is not None:
            cur_on = bool(inp.on_773)
            if self._last_on is None or cur_on != self._last_on:
                self._unit_edge = None if self._last_on is None else now
                self._ran_edge = cur_on and inp.f_comp is not None and inp.f_comp > 0
                self._last_on = cur_on

        # vermogensmodus
        ref = inp.t_supply if s.setpoint_basis == "supply" else inp.t_return
        running = inp.f_comp is not None and inp.f_comp > 0
        if inp.defrost:
            self._defrost_end = now
        settled = (running and not inp.defrost and self._run_since is not None
                   and now - self._run_since >= s.ramp_grace_min * 60
                   and (self._defrost_end is None or now - self._defrost_end >= s.ramp_grace_min * 60))
        # aanloop na start of ontdooien is geen tekort: dan niet opschalen
        shortfall = (target - ref) if (target is not None and ref is not None and settled) else None
        # voorverwarmen op goedkope stroom mag nooit tot opschalen (Boost) leiden
        mode_short = None if shortfall is None else shortfall - max(0.0, inp.price_supply_lift or 0.0)
        room_short = worst - max(0.0, inp.plan_offset or 0.0)     # kamertekort t.o.v. het gewone doel
        mode, mode_reason = self._power_mode(ta, mode_short, now, room_short)

        # voorgenomen writes (nooit uitgevoerd in fase 1)
        blocks: list[str] = []
        if not inp.critical_ok:
            blocks.append("kritieke Modbus-data niet vers")
        if inp.fault:
            blocks.append("storing actief")
        if inp.defrost:
            blocks.append("ontdooien actief")
        planned = self._plan(inp, desired_on, target, mode, dhw, now, blocks)

        return {
            "season_heating": self.season, "heat_demand": self.demand,
            "demand_level": None if level is None else round(level, 1),
            "worst_deficit": round(worst, 2), "outdoor_used": ta,
            "base_curve": round(base, 1), "curve": round(curve, 1), "model_supply": inp.supply_model,
            "model_weight": round(w, 2), "room_boost": round(boost, 1), "offset": self.offset,
            "feedforward": round(ff, 2), "trim": self.trim, "trim_reason": self.trim_reason,
            "room_deficits": {k: round(v, 2) for k, v in eff.items()},
            "supply_target": target, "shortfall": None if shortfall is None else round(shortfall, 1),
            "unit_on_desired": desired_on, "source_support": source_support, "base_load": base_load,
            "source_hold": source_hold, "run_keep": run_keep,
            "v4_steer": steer,
            "power_mode_desired": mode, "power_mode_name": MODE_NAMES[mode], "power_mode_reason": mode_reason,
            "dhw_setpoint_advice": dhw["target"], "dhw_reason": dhw["reason"], "dhw_recovery": dhw["recovery"],
            "legionella_days": dhw["legionella_days"], "legionella_warning": dhw["legionella_warning"],
            "planned_writes": planned, "blocks": blocks, "notes": notes,
            "summary": "; ".join(f"{p['name']}→{p['value_text']}" for p in planned) or "geen wijzigingen",
        }

    # ------------------------------------------------------------------ onderdelen
    @property
    def running(self) -> bool:
        """Compressor draait nu (ontdooien telt mee)."""
        return self._run_since is not None

    def _track_run(self, inp: Inputs, now: float) -> None:
        if inp.f_comp is None:
            return
        if inp.f_comp > 0:
            self._ran_edge = True
            if self._run_since is None:
                self._run_since = now
        elif not inp.defrost:
            self._run_since = None

    def _run_keep(self, inp: Inputs, now: float) -> float | None:
        """Laagste aanvoersetpoint waarbij de compressor zijn minimale looptijd volmaakt (None = geen ondergrens).

        De unit slaat zelf af zodra het setpoint onder de watertemperatuur zakt. Een verlaging vlak na de start gaf
        zo stookbeurten van een kwartier in plaats van min_on_min."""
        s = self.s
        if (not inp.on_773 or not inp.f_comp or inp.f_comp <= 0 or inp.defrost or self._run_since is None
                or now - self._run_since >= s.min_on_min * 60 or inp.set_769 is None or inp.t_supply is None):
            return None
        return float(min(inp.set_769, math.ceil(inp.t_supply) + 1, s.max_supply))

    def _pt_on(self, inp: Inputs) -> bool:
        return inp.pomp_t_power_w is not None and inp.pomp_t_power_w >= self.s.dhw_power_on_w

    def _source_hold(self, inp: Inputs, want: bool, block: bool, now: float) -> bool:
        # stopt de compressor tijdens het doordraaien even zelf, dan blijft de unit aan: hij hervat vanzelf
        ok = (bool(self.s.dhw_ride) and not want and not block and self.season and bool(inp.on_773)
              and (self._run_since is not None or self._hold_since is not None) and self._pt_on(inp))
        if not ok:
            self._hold_since = None
            return False
        if self._hold_since is None:
            self._hold_since = now
        return now - self._hold_since < self.s.dhw_hold_max_min * 60

    def _ride_along(self, inp: Inputs, want: float, reason: str, now: float) -> tuple[float, str]:
        """Tapwater alleen boven het minimum opwarmen terwijl de buitenunit toch al draait.

        Pomp T haalt zijn warmte uit de cv-kring. Staat de buitenunit stil, dan koelt Pomp T die kring af en moet de
        unit er apart voor aan. Daarom blijft het setpoint op het minimum tot er een stookbeurt loopt en de boiler
        ver genoeg is afgekoeld om meteen te starten. Zakt hij eerder tot onder het minimum, dan start Pomp T
        gewoon zelf: er is dus altijd warm water."""
        s, on = self.s, self._pt_on(inp)
        running = inp.f_comp is not None and inp.f_comp > 0
        r = self._ride
        if r is None and on and inp.dhw_set is not None and s.dhw_floor < inp.dhw_set <= s.dhw_max:
            r = self._ride = {"temp": float(inp.dhw_set), "t": now, "seen": True, "idle": None}   # al bezig (herstart)
        if r is not None:
            if on:
                r["seen"], r["idle"] = True, None
            elif r["seen"] and r["idle"] is None:
                r["idle"] = now
            done = (now - r["idle"] >= 120) if r["idle"] is not None else (
                not r["seen"] and (now - r["t"] >= s.dhw_ride_start_min * 60 or not running))
            if not done:
                return r["temp"], "lift mee met een stookbeurt"
            self._ride = None
        lift = want if want > s.dhw_floor else min(s.dhw_max, s.dhw_floor + s.dhw_ride_lift)
        start = lift - (inp.pt_restart_diff if (inp.pt_restart_diff or 0) >= 2 else 5.0)   # hieronder start Pomp T
        if want > s.dhw_floor:
            due = on or inp.dhw_bottom <= start - 1       # draait Pomp T al, dan mag hij meteen door tot het hogere doel
        else:
            due = inp.dhw_bottom <= start - 2 and (inp.price_rank is None or inp.price_rank <= s.dhw_ride_rank)
        ready = (running and not inp.defrost and self._run_since is not None
                 and now - self._run_since >= s.dhw_ride_min * 60)
        if ready and due and lift > s.dhw_floor:
            self._ride = {"temp": lift, "t": now, "seen": on, "idle": None}
            return lift, "lift mee met een stookbeurt"
        return s.dhw_floor, f"{reason}; wacht op een stookbeurt" if want > s.dhw_floor else reason

    def _update_demand(self, calling: bool, holding: bool, now: float) -> None:
        s = self.s
        if not self.demand:
            if calling:
                if self._call_since is None:
                    self._call_since = now
                if now - self._call_since >= s.demand_on_delay_s:
                    self.demand, self._idle_since = True, None
            else:
                self._call_since = None
        else:
            if holding:
                self._idle_since = None
            else:
                if self._idle_since is None:
                    self._idle_since = now
                if now - self._idle_since >= s.demand_off_delay_s:
                    self.demand, self._call_since = False, None

    def _filter(self, valid: list[Room], dt: float, now: float) -> dict[str, float]:
        """Gefilterd, gewogen kamertekort. Kamers met de TRV-sensor: 30 min middelen en half gewicht."""
        s, out = self.s, {}
        for r in valid:
            tau = (s.trv_filter_min if r.trv_sensor else s.good_filter_min) * 60
            prev = self._ema.get(r.name)
            a = 1.0 if prev is None or dt <= 0 else 1 - math.exp(-dt / tau)
            val = r.deficit if prev is None else prev + a * (r.deficit - prev)
            old_t = self._prev_target.get(r.name)
            if old_t is not None and abs(r.target - old_t) >= 0.3:
                self._target_changed = now
                if prev is not None:
                    val = prev                     # een doelstap is geen "kou": filter niet laten springen
            self._prev_target[r.name] = r.target
            self._ema[r.name] = val
            out[r.name] = val * (s.trv_weight if r.trv_sensor else 1.0)
        return out

    def _feedforward(self, valid: list[Room], now: float) -> float:
        """Doel boven het gebruikelijke doel (meest voorkomend in 24 u) → aanvoer meteen een stukje mee."""
        s = self.s
        if self._ref_t is None or now - self._ref_t >= 600:
            self._ref_t = now
            for r in valid:
                self._refs.setdefault(r.name, deque(maxlen=144)).append(round(r.target * 2) / 2)
        steps = []
        for r in valid:
            hist = self._refs.get(r.name)
            if hist and r.valve is not None:
                ref = Counter(hist).most_common(1)[0][0]
                steps.append(r.target - ref)
        if not steps:
            return 0.0
        return max(-s.ff_max, min(s.ff_max, s.ff_k * sum(steps) / len(steps)))

    def _trim_update(self, valves: list[float], worst: float, now: float, active: bool) -> None:
        """Elke 30 min: meest open klep gemiddeld hoog én echt tekort → +0,5 K; laag en geen tekort → −0,5 K."""
        s = self.s
        if not active or not valves:
            self._acc_t0, self._acc_valve = None, []
            return
        if self._acc_t0 is None:
            self._acc_t0 = now
        self._acc_valve.append(max(valves))
        if now - self._acc_t0 < s.trim_interval_min * 60:
            return
        vmax = sum(self._acc_valve) / len(self._acc_valve)
        self._acc_t0, self._acc_valve = now, []
        frozen = self._target_changed is not None and now - self._target_changed < s.trim_freeze_min * 60
        prev, self._last_worst = getattr(self, "_last_worst", None), worst
        # alleen bevriezen zolang de kamers ook echt opwarmen; groeit of blijft het tekort, of is het groot: omhoog
        improving = prev is not None and worst < prev - 0.1
        if frozen and now - self._target_changed >= 3600 and (not improving or worst >= 1.5):
            frozen = False
        if vmax >= s.valve_high and worst >= s.trim_deficit_up and frozen:
            # opwarmen na een doelwijziging (ochtend, thuiskomen, prijs) is geen structureel tekort: niet omhoog
            self.trim_reason = f"opwarmen na doelwijziging (klep {vmax:.0f}%): gelijk"
        elif vmax >= s.valve_high and worst >= s.trim_deficit_up:
            self.trim = min(s.trim_max, self.trim + s.trim_step)
            self.trim_reason = f"klep {vmax:.0f}% en tekort {worst:.1f} K: +{s.trim_step:g}"
        elif (vmax <= s.valve_low and worst <= 0.1) or worst <= s.trim_down_k:
            self.trim = max(s.trim_min, self.trim - s.trim_step)
            self.trim_reason = f"klep {vmax:.0f}%, tekort {worst:.1f} K: −{s.trim_step:g}"
        else:
            self.trim_reason = f"klep {vmax:.0f}%, tekort {worst:.1f} K: gelijk"

    def _learn(self, now: float, active: bool) -> None:
        """Elke 6 uur: zat de bijsturing gemiddeld ≥ 1 K hoog (of laag), dan neemt de offset 0,5 K over."""
        s = self.s
        if not active:
            return
        if self._off_t0 is None:
            self._off_t0 = now
        self._off_sum += self.trim
        self._off_n += 1
        if now - self._off_t0 < s.offset_interval_h * 3600:
            return
        avg = self._off_sum / max(1, self._off_n)
        self._off_t0, self._off_sum, self._off_n = now, 0.0, 0
        if avg >= s.offset_trigger and self.offset < s.offset_limit:
            self.offset = min(s.offset_limit, self.offset + s.offset_step)
            self.trim = max(s.trim_min, self.trim - s.offset_step)
        elif avg <= -s.offset_trigger and self.offset > -s.offset_limit:
            self.offset = max(-s.offset_limit, self.offset - s.offset_step)
            self.trim = min(s.trim_max, self.trim + s.offset_step)

    def _power_mode(self, ta: float | None, shortfall: float | None, now: float,
                    room_short: float = 0.0) -> tuple[int, str]:
        s = self.s
        if ta is not None:
            if ta > s.silent_above:
                self.cold = False
            elif ta <= s.silent_release:
                self.cold = True
            elif self.cold is None:                 # na (her)start in de hysteresezone: kies op het midden
                self.cold = ta <= (s.silent_release + s.silent_above) / 2
        if not self.cold:
            self._idx = 0
            self._t.clear()
            return SILENT, f"buiten boven {s.silent_above:g} °C: altijd Stil"
        normal_floor = bool(s.normal_when_cold) or (ta is not None and ta < s.normal_floor_below)
        floor = 1 if normal_floor else 0
        hold_ok = self._mode_changed is None or now - self._mode_changed >= s.mode_hold_min * 60
        if self._idx < floor:
            self._idx, self._mode_changed = floor, now
        has = shortfall is not None
        if self._idx == 0 and self._held("up1", has and shortfall >= s.shortfall_normal_k, now, s.shortfall_normal_min) and hold_ok:
            self._idx, self._mode_changed = 1, now
            self._t.clear()
        room_cold = self._held("room", room_short >= s.boost_room_k, now, s.boost_room_min)
        if self._idx == 2 and room_short < s.boost_room_k - 0.5 and hold_ok:
            self._idx, self._mode_changed = 1, now                 # kamers weer bijna op doel: geen Boost meer
            self._t.clear()
        elif self._idx == 1 and room_cold and self._held("up2", has and shortfall >= s.shortfall_boost_k, now, s.shortfall_boost_min) and hold_ok:
            self._idx, self._mode_changed = 2, now
            self._t.clear()
        elif self._idx > floor and self._held("down", has and shortfall <= s.deescalate_k, now, s.deescalate_min) and hold_ok:
            self._idx -= 1
            self._mode_changed = now
            self._t.clear()
        value = _VAL[self._idx]
        why = "koud: start Stil, schaalt op bij aanhoudend tekort" if self._idx == 0 else "opgeschaald wegens aanhoudend tekort"
        if floor and self._idx == floor:
            why = (f"buiten onder {s.silent_release:g} °C: minimaal Normaal" if s.normal_when_cold
                   else f"onder {s.normal_floor_below:g} °C: minimaal Normaal")
        return value, why

    def _block_lim(self, inp: Inputs) -> float | None:
        """Prijs vanaf waar niet gestookt wordt: van de coördinator (duurste uren, aanwezigheid) of de vaste grens."""
        if inp.block_given:
            return inp.block_limit
        return self.s.price_block if self.s.price_block > 0 else None

    def _dhw(self, inp: Inputs, now: float) -> dict:
        s = self.s
        top = inp.dhw_top
        if top is not None and (top >= s.legionella_temp or (inp.disinfection or 0) > 0):
            self.last_hot = inp.wall
        days = None if self.last_hot is None else round((inp.wall - self.last_hot) / 86400, 1)
        warn = days is not None and days > s.legionella_warn_days
        price = inp.price
        rank = inp.price_rank
        if price is None:
            want, reason = s.dhw_floor, "geen prijs: minimum"
        elif price >= 0 and rank is not None:
            what = "gunstigste (prijs ÷ COP Pomp T)" if inp.dhw_eff else "goedkoopste"
            if rank <= s.dhw_rank_max:
                want, reason = s.dhw_temp_cheap, f"{what} {s.dhw_rank_max:.0%} van het etmaal"
            elif rank <= s.dhw_rank_mid:
                want, reason = s.dhw_temp_normal, f"{what} {s.dhw_rank_mid:.0%} van het etmaal"
            else:
                want, reason = s.dhw_floor, f"niet bij de {what.split(' ')[0]} uren: minimum"
        elif price < 0:
            want, reason = s.dhw_max_negative, "negatieve prijs: maximaal laden"
        elif price < s.price_cheap:
            want, reason = s.dhw_temp_cheap, "goedkoop"
        elif price < s.price_normal:
            want, reason = s.dhw_temp_normal, "normaal"
        elif price < s.price_expensive:
            want, reason = s.dhw_temp_mid, "iets duur"
        else:
            want, reason = s.dhw_floor, "duur: minimum"
        if price is None or price >= 0:
            want = min(want, s.dhw_max)
        want = max(want, s.dhw_floor)
        urgent = price is not None and price < 0
        lim = self._block_lim(inp)
        if price is not None and lim is not None and price >= lim:
            want, reason, urgent = s.dhw_floor, f"stroom ≥ € {lim:.2f}: alleen bijwarmen onder 40 °C", True
            if not inp.vacation:
                old = self._dhw_target
                self._dhw_target, self._dhw_changed = min(want, old) if old else want, now
                recovery = top is not None and top < s.dhw_floor - 2
                return {"target": self._dhw_target, "reason": reason, "recovery": recovery,
                        "legionella_days": days, "legionella_warning": warn}
        if inp.vacation:
            want, reason, urgent = s.vacation_dhw, "vakantiemodus", False
        elif inp.dhw_need is not None and inp.dhw_need > want:
            want, reason, urgent = inp.dhw_need, inp.dhw_need_reason or "tapmoment", True
        if (s.dhw_ride and self.season and not urgent and not inp.vacation and inp.dhw_bottom is not None
                and not (inp.disinfection or 0) > 0):
            want, reason = self._ride_along(inp, want, reason, now)
        else:
            self._ride = None
        old = self._dhw_target
        # warmtepomp net gestopt terwijl er warmtevraag is (herstartpauze): Pomp T niet nú laten starten, want die
        # koelt de cv-kring af zonder dat er iets bijkomt. Ophogen wacht tot de compressor weer draait (max 20 min).
        f = inp.f_comp
        if f is not None:
            if f <= 0 < (self._f_prev or 0) and not inp.defrost:
                self._comp_stop = now
            elif f > 0:
                self._comp_stop = None
            self._f_prev = f
        pause = (self._comp_stop is not None and now - self._comp_stop < s.dhw_pause_wait_min * 60
                 and self.season and self.demand)
        if pause and not urgent and old is not None and want > old:
            recovery = top is not None and top < s.dhw_floor - 2
            return {"target": old, "reason": f"{reason}; wacht tot de warmtepomp weer draait", "recovery": recovery,
                    "legionella_days": days, "legionella_warning": warn}
        if old is None or urgent or abs(want - old) >= 5 or (
                self._dhw_changed is not None and now - self._dhw_changed >= s.dhw_hold_min * 60 and want != old):
            self._dhw_target, self._dhw_changed = want, now
        recovery = top is not None and top < s.dhw_floor - 2
        return {"target": self._dhw_target, "reason": reason, "recovery": recovery,
                "legionella_days": days, "legionella_warning": warn}

    def _plan(self, inp, desired_on, target, mode, dhw, now, blocks) -> list[dict]:
        s = self.s
        out: list[dict] = []

        def add(slave, reg, name, value, current, text, note=""):
            out.append({"slave": slave, "register": reg, "name": name, "value": value,
                        "value_text": text, "current": current, "note": note})

        if desired_on is not None and inp.on_773 is not None and desired_on != bool(inp.on_773):
            edge_age = None if self._unit_edge is None else now - self._unit_edge
            if desired_on and edge_age is not None and edge_age < s.min_off_min * 60:
                blocks.append("minimale stilstandstijd")
            elif (not desired_on and edge_age is not None and edge_age < s.min_on_min * 60
                  and not (self._ran_edge and inp.f_comp is not None and inp.f_comp <= 0 and not inp.defrost)):
                # is de compressor na zijn beurt zelf al gestopt, dan mag de unit uit: aan laten staan gaf alleen
                # een extra start zodra het water was afgekoeld
                blocks.append("minimale looptijd")
            else:
                add(1, 773, "aan/uit", int(desired_on), inp.on_773, "aan" if desired_on else "uit")
        if target is not None and inp.set_769 is not None and abs(target - inp.set_769) >= 0.75:   # hysterese
            add(1, 769, "aanvoersetpoint", int(round(target)), inp.set_769, f"{round(target)} °C")
        if inp.power_775 is not None and int(inp.power_775) != mode and (self.demand or bool(desired_on)):
            add(1, 775, "vermogensmodus", mode, inp.power_775, MODE_NAMES[mode])
        if dhw["target"] is not None and inp.dhw_set is not None and abs(dhw["target"] - inp.dhw_set) >= 1:
            add(2, 6, "tapwatersetpoint", int(dhw["target"]), inp.dhw_set, f"{int(dhw['target'])} °C", dhw["reason"])
        return out
