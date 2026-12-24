"""Draai met:  python3 tests/test_core.py   (geen Home Assistant of pytest nodig)."""
import asyncio, importlib.util, sys, types, os

PKG = os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte")
pkg = types.ModuleType("dw"); pkg.__path__ = [PKG]; sys.modules["dw"] = pkg
def load(name):
    spec = importlib.util.spec_from_file_location(f"dw.{name}", os.path.join(PKG, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec); sys.modules[f"dw.{name}"] = mod; spec.loader.exec_module(mod); return mod
bus, regs, eng = load("bus"), load("registers"), load("engine")

# ---- Modbus-framing (zelfde testframe als modbus_test.sh: slave 2, reg 52, 1 woord)
def test_crc_matches_known_frame():
    assert bus.build_read_request(2, 52, 1).hex(" ") == "02 03 00 34 00 01 c5 f7"

# ---- Nep-DR164 met registerwaarden uit de echte payload
SUN = {0: 4096, 33: 65535, 34: 65535, 39: 60, 64: 39, 74: 9, 79: 22, 80: 23, 89: 65486, 26: 161}
class FakeDR164:
    def __init__(self, bus_, regsmap, bad=(), silent=False):
        self.bus, self.map, self.bad, self.silent, self.sent = bus_, regsmap, set(bad), silent, []
    async def send(self, frame):
        self.sent.append(frame)
        if self.silent: return
        slave, start, count = frame[0], int.from_bytes(frame[2:4], "big"), int.from_bytes(frame[4:6], "big")
        if any(a in self.bad for a in range(start, start + count)):
            self.bus.feed(bus.add_crc(bytes([slave, 0x83, 2]))); return
        words = b"".join(self.map.get((slave, a), 0).to_bytes(2, "big") for a in range(start, start + count))
        resp = bus.add_crc(bytes([slave, 3, 2 * count]) + words)
        self.bus.feed(resp[:4]); self.bus.feed(resp[4:])      # gesegmenteerd aanleveren

def make_bus(**kw):
    holder = {}
    async def send(frame): await holder["dev"].send(frame)
    b = bus.ModbusBus(send, timeout=kw.pop("timeout", 0.2), quiet=0.05, gap=0.0)
    holder["dev"] = FakeDR164(b, {(1, a): v for a, v in SUN.items()}, **kw)
    return b, holder["dev"]

def test_read_and_segmented_frames():
    async def go():
        b, _ = make_bus()
        assert await b.read_holding(1, 79, 2) == [22, 23]
    asyncio.run(go())

def test_adaptive_split_on_exception():
    async def go():
        b, _ = make_bus(bad=[65])
        out, failed = await bus.read_registers(b, 1, 63, 4)
        assert failed == [65] and out[64] == 39 and out[63] == 0 and out[66] == 0
    asyncio.run(go())

def test_timeout_is_not_split_and_late_frame_ignored():
    async def go():
        b, dev = make_bus(silent=True)
        try:
            await b.read_holding(1, 79, 2); assert False
        except bus.ModbusTimeout: pass
        b.feed(bus.add_crc(bytes([1, 3, 4, 0, 22, 0, 23])))   # laat frame: genegeerd
        assert len(dev.sent) == 1
    asyncio.run(go())

# ---- Decodering met echte payloads
def test_decode_sunrain_and_signed():
    store = {(1, a): (v, 100.0) for a, v in SUN.items()}
    v = regs.decode_all(store, 100.0)
    assert v["t_supply"] == 23 and v["t_return"] == 22 and v["t_ambient"] == 9
    assert v["t_user_return"] is None                      # 65486 = -50 = geen sensor
    assert v["fault_active"] is False                      # 65535 = geen storing
    assert v["compressor_running"] is True and regs.run_state_text(v["run_state_1"], v["compressor_running"]) == "Draait"

def test_decode_negative_outdoor():
    v = regs.decode_all({(1, 74): (65526, 0.0)}, 0.0)       # -10 °C
    assert v["t_ambient"] == -10

def test_decode_meters_from_real_payload():
    store = {}
    for a, x in {4: 0, 5: 2090, 6: 0, 7: 2049, 8: 0, 9: 41, 12: 0, 13: 7006, 14: 0, 15: 33}.items(): store[(14, a)] = (x, 0.0)
    for a, x in {12: 2316, 13: 224, 14: 390, 16: 753, 17: 5002}.items(): store[(5, a)] = (x, 0.0)
    store[(64 and 1, 64)] = (39, 0.0)
    v = regs.decode_all(store, 0.0)
    assert v["ao_hm_t_in"] == 20.9 and v["ao_hm_t_ret"] == 20.49 and v["ao_hm_t_diff"] == 0.41
    assert abs(v["ao_hm_flow"] - 11.68) < 0.01 and v["ao_hm_kw"] == 0.33
    assert v["ao_pm_w"] == 390 and v["ao_pm_v"] == 231.6 and v["ao_pm_hz"] == 50.02
    assert v["cop_ao"] == round(0.33 * 1000 / 390, 2)

def test_stale_values_dropped():
    assert regs.decode_all({(1, 64): (39, 0.0)}, 500.0)["f_comp"] is None

# ---- Engine
def rooms(valve=0.0, cur=20.0, tgt=20.5):
    return [eng.Room("kamer", True, "heat", cur, tgt, valve)]
def inp(now, **kw):
    base = dict(now=now, wall=1.7e9 + now, outdoor=0.0, rooms=rooms(60, 19.5, 20.5), f_comp=30, t_supply=30, t_return=28,
                on_773=0, set_769=25, power_775=2, critical_ok=True, dhw_top=45, dhw_set=45, price=0.25)
    base.update(kw); return eng.Inputs(**base)

def test_bundled_demand_start_05_below_stop_05_above():
    e = eng.Engine(eng.Settings(keep_on_below=-10))
    for t in range(0, 600, 30):                           # klep 30 % maar 0,5 K boven doel
        d = e.update(inp(t, rooms=rooms(30, 21.0, 20.5)))
    assert d["heat_demand"] is False
    for t in range(600, 1200, 30):                        # 0,2 K onder doel, klep open: nog niet starten
        d = e.update(inp(t, rooms=rooms(30, 20.3, 20.5)))
    assert d["heat_demand"] is False
    for t in range(1200, 2400, 30):                       # 0,5 K onder doel: starten
        d = e.update(inp(t, rooms=rooms(60, 20.0, 20.5)))
    assert d["heat_demand"] is True
    for t in range(2400, 3000, 30):                       # op doel + 0,3 met open klep: doorladen
        d = e.update(inp(t, rooms=rooms(30, 20.8, 20.5)))
    assert d["heat_demand"] is True
    for t in range(3000, 4200, 30):                       # doel + 0,5 bereikt: klaar
        d = e.update(inp(t, rooms=rooms(20, 21.0, 20.5)))
    assert d["heat_demand"] is False

def test_unit_off_after_runtime_not_fixed_delay():
    e = eng.Engine(eng.Settings(keep_on_below=-10))
    for t in range(0, 7200, 30):                          # 2 uur warmtevraag, compressor draait
        d = e.update(inp(t, rooms=rooms(60, 19.5, 20.5), on_773=1, f_comp=40))
    off = None
    for t in range(7200, 7200 + 3600, 30):                # alles op temperatuur
        d = e.update(inp(t, rooms=rooms(0, 20.8, 20.5), on_773=1, f_comp=30))
        if d["unit_on_desired"] is False:
            off = t - 7200; break
    assert off is not None and off <= 15 * 60, off        # binnen ~10 min (kamerfilter + vraag-debounce), niet na 45 min
    e = eng.Engine(eng.Settings(keep_on_below=-10))       # kort gedraaid: eerst minimale looptijd vol maken
    for t in range(0, 600, 30):
        e.update(inp(t, rooms=rooms(60, 19.5, 20.5), on_773=1, f_comp=40))
    off = None
    for t in range(600, 4200, 30):
        d = e.update(inp(t, rooms=rooms(0, 20.8, 20.5), on_773=1, f_comp=30))
        if d["unit_on_desired"] is False:
            off = t; break
    assert off is not None and 29 * 60 <= off <= 32 * 60, off

def test_no_switch_off_right_after_restart():
    e = eng.Engine(eng.Settings(keep_on_below=-10))       # herstart: nog geen kamers/kleppen ingelezen
    d = e.update(inp(1000, rooms=[], on_773=1, f_comp=40))
    assert d["unit_on_desired"] is None, d["unit_on_desired"]
    for t in range(1000, 1000 + 14 * 60, 30):
        assert e.update(inp(t, rooms=[], on_773=1, f_comp=40))["unit_on_desired"] is not False
    late = [e.update(inp(t, rooms=[], on_773=1, f_comp=40))["unit_on_desired"] for t in range(1000 + 16 * 60, 1000 + 40 * 60, 30)]
    assert False in late                                  # daarna gewoon uit na de minimale looptijd

def test_demand_needs_delay_and_curve():
    e = eng.Engine(eng.Settings())
    assert e.update(inp(0))["heat_demand"] is False
    d = e.update(inp(130))
    assert d["heat_demand"] is True
    assert d["base_curve"] == 31.0                       # 31 - 0,5 x 0
    assert d["supply_target"] == 31.0                    # geen directe kamerboost meer
    assert d["unit_on_desired"] is True

def run(e, t0, t1, step=60, **kw):
    d = None
    for t in range(t0, t1, step):
        d = e.update(inp(t, **kw))
    return d

def test_target_never_above_max():
    e = eng.Engine(eng.Settings(max_supply=40.0))
    d = run(e, 0, 6 * 3600, outdoor=-10, rooms=rooms(100, 15, 21))       # hele middag koud met klep open
    assert d["trim"] == 4.0 and d["supply_target"] == 40.0                # 36 + 4 begrensd op 40

# ---- 3.3: rustige regeling
def test_trim_slow_steps_up_and_down():
    e = eng.Engine(eng.Settings())
    d = run(e, 0, 30 * 60 + 60, rooms=rooms(100, 19.5, 20.5))
    assert d["trim"] == 0.5                                              # één stap per half uur
    d = run(e, 31 * 60, 61 * 60 + 60, rooms=rooms(100, 19.5, 20.5))
    assert d["trim"] == 1.0
    d = run(e, 62 * 60, 4 * 3600, rooms=rooms(40, 20.6, 20.5))           # klep weinig open, geen tekort
    assert d["trim"] < 0 and d["supply_target"] < 31.0

def test_trim_holds_between_60_and_90_percent():
    e = eng.Engine(eng.Settings())
    d = run(e, 0, 3 * 3600, rooms=rooms(75, 20.3, 20.5))
    assert d["trim"] == 0.0

def test_preset_step_feedforward_and_freeze():
    e = eng.Engine(eng.Settings())
    run(e, 0, 6 * 3600, rooms=rooms(70, 19.5, 19.5))                     # gebruikelijk doel 19,5
    d = run(e, 6 * 3600, 6 * 3600 + 50 * 60, rooms=rooms(100, 19.5, 20.5))   # goedkoop: +1 K
    assert d["feedforward"] == 0.5 and d["trim"] == 0.0                  # meteen +0,5, klepbijsturing wacht
    assert "doelwijziging" in d["trim_reason"]

def test_trim_down_when_all_rooms_above_target_even_with_open_valves():
    e = eng.Engine(eng.Settings(), {"v": 5, "trim": 3.5})
    assert e.trim == 3.5
    run(e, 0, 2 * 3600, rooms=rooms(95, 20.8, 20.5))                      # doorladen: klep open, kamer boven doel
    assert e.trim <= 2.0, e.trim
    assert eng.Engine(eng.Settings(), {"v": 4, "trim": 3.5}).trim == 0.0   # opgelopen bijsturing uit 3.8.8 niet overnemen

def test_silent_first_when_cold_and_ramp_is_not_shortfall():
    e = eng.Engine(eng.Settings(normal_when_cold=0, keep_on_below=-10))
    cold = dict(outdoor=-1.0, rooms=rooms(80, 19.8, 20.5), on_773=1, f_comp=40)
    modes = [e.update(inp(t, t_supply=22, **cold))["power_mode_desired"] for t in range(0, 19 * 60, 30)]
    assert all(m == eng.SILENT for m in modes), modes                     # aanloop: koud water telt niet
    later = [e.update(inp(t, t_supply=22, **cold))["power_mode_desired"] for t in range(19 * 60, 45 * 60, 30)]
    assert later[0] == eng.SILENT and later[-1] == eng.NORMAL             # na aanloop + 10 min tekort: Normaal

def test_trv_sensor_room_counts_less():
    good = eng.Engine(eng.Settings()); trv = eng.Engine(eng.Settings())
    r_good = [eng.Room("k", True, "heat", 19.5, 20.5, 100)]
    r_trv = [eng.Room("k", True, "heat", 19.5, 20.5, 100, trv_sensor=True)]
    for t in range(0, 20 * 60, 60):
        dg = good.update(inp(t, rooms=[eng.Room("k", True, "heat", 20.5, 20.5, 100)] if t == 0 else r_good))
        dt = trv.update(inp(t, rooms=[eng.Room("k", True, "heat", 20.5, 20.5, 100, trv_sensor=True)] if t == 0 else r_trv))
    assert dg["worst_deficit"] > 0.9 and dt["worst_deficit"] < 0.25      # snelle dip telt bij TRV-sensor nauwelijks

def test_offset_reset_and_symmetric_learning():
    e = eng.Engine(eng.Settings(), {"offset": 4.0, "last_hot": None})    # oude, vastgelopen offset
    assert e.offset == 0.0
    e.trim = 2.0
    run(e, 0, 6 * 3600 + 120, rooms=rooms(75, 20.4, 20.5))
    assert e.offset == 0.5 and e.trim == 1.5
    e.trim = -2.0
    run(e, 6 * 3600 + 120, 12 * 3600 + 240, rooms=rooms(75, 20.4, 20.5))
    assert e.offset == 0.0                                                # omlaag even makkelijk als omhoog
    e2 = eng.Engine(eng.Settings(), e.export_state())
    assert e2.trim == e.trim and e2.offset == e.offset

def test_silent_above_3_even_with_shortfall():
    e = eng.Engine(eng.Settings())
    for t in range(0, 3000, 30):
        d = e.update(inp(t, outdoor=8.0, t_supply=20))
    assert d["power_mode_desired"] == eng.SILENT

def test_cold_escalates_then_deescalates():
    e = eng.Engine(eng.Settings())
    seen = []
    for t in range(0, 10800, 30):                         # aanhoudend tekort van >3 K bij -5 °C, kamers 2 K te koud
        seen.append(e.update(inp(t, outdoor=-5.0, rooms=rooms(80, 19, 21), t_supply=27))["power_mode_desired"])
    assert eng.NORMAL in seen and seen[-1] == eng.BOOST
    for t in range(10800, 15600, 30):                      # setpoint gehaald: terug naar Normaal (bodem bij kou)
        d = e.update(inp(t, outdoor=-5.0, rooms=rooms(80, 19, 21), f_comp=30, t_supply=40))
    assert d["power_mode_desired"] == eng.NORMAL

def test_no_boost_without_real_room_deficit():
    e = eng.Engine(eng.Settings())
    for t in range(0, 14400, 30):                         # aanvoer haalt doel niet, kamers maar 0,8 K te koud
        d = e.update(inp(t, outdoor=-5.0, rooms=rooms(80, 20.2, 21), t_supply=27))
        assert d["power_mode_desired"] != eng.BOOST

def test_cold_starts_normal_and_stays_normal():
    e = eng.Engine(eng.Settings())
    for t in range(0, 3600, 30):                          # 1 °C, aanvoer schiet door: toch Normaal
        d = e.update(inp(t, outdoor=1.0, rooms=rooms(80, 19, 21), f_comp=30, t_supply=45))
        assert d["power_mode_desired"] == eng.NORMAL

def test_cold_old_behaviour_when_disabled():
    e = eng.Engine(eng.Settings(normal_when_cold=0.0))
    seen = []
    for t in range(0, 10800, 30):
        seen.append(e.update(inp(t, outdoor=-5.0, rooms=rooms(80, 19, 21), t_supply=27))["power_mode_desired"])
    assert seen[0] == eng.SILENT and seen[-1] == eng.BOOST
    for t in range(10800, 15600, 30):
        d = e.update(inp(t, outdoor=-5.0, rooms=rooms(80, 19, 21), f_comp=30, t_supply=40))
    assert d["power_mode_desired"] == eng.SILENT

def test_restart_in_hysteresis_band_picks_middle():
    e = eng.Engine(eng.Settings()); e.update(inp(0, outdoor=2.3))
    assert e.cold is True                                    # 2,3 ≤ 2,5 (midden van 2 en 3)
    e = eng.Engine(eng.Settings()); e.update(inp(0, outdoor=2.8))
    assert e.cold is False

def test_hysteresis_2_3_degrees():
    e = eng.Engine(eng.Settings()); e.update(inp(0, outdoor=1.0))
    assert e.cold is True
    e.update(inp(30, outdoor=2.5)); assert e.cold is True      # tussen 2 en 3: blijft zoals het was
    e.update(inp(60, outdoor=3.5)); assert e.cold is False

def test_no_writes_without_fresh_critical_data_and_fault_block():
    e = eng.Engine(eng.Settings())
    e.update(inp(0)); d = e.update(inp(130, critical_ok=False, fault=True))
    assert "kritieke Modbus-data niet vers" in d["blocks"] and "storing actief" in d["blocks"]

def test_dhw_tiers_and_floor_and_negative():
    for price, want in ((0.10, 60), (0.22, 55), (0.28, 50), (0.40, 45), (-0.02, 70)):
        e = eng.Engine(eng.Settings()); d = e.update(inp(0, price=price))
        assert d["dhw_setpoint_advice"] == want, (price, d["dhw_setpoint_advice"])
    e = eng.Engine(eng.Settings()); assert e.update(inp(0, price=None))["dhw_setpoint_advice"] == 45

def test_source_support_when_pomp_t_runs_on_cold_return():
    e = eng.Engine(eng.Settings())
    d = e.update(inp(0, outdoor=12.0, rooms=rooms(0, 21, 20.5), pomp_t_power_w=300, t_source_in=15))
    assert d["source_support"] is True and d["supply_target"] == 30.0 and d["unit_on_desired"] is True

def test_legionella_tracking():
    e = eng.Engine(eng.Settings()); e.update(inp(0, dhw_top=61))
    d = e.update(inp(86400 * 15, dhw_top=45)); assert d["legionella_days"] == 15.0 and d["legionella_warning"] is True

def test_summer_no_heating_season():
    e = eng.Engine(eng.Settings()); e.update(inp(0, outdoor=20))
    d = e.update(inp(200, outdoor=20)); assert d["season_heating"] is False and d["supply_target"] is None

def test_stop_after_delay_when_warm_outside():
    e = eng.Engine(eng.Settings())
    e.update(inp(0, outdoor=12, on_773=0, rooms=rooms(0, 21, 20.5)))
    e.update(inp(10, outdoor=12, on_773=1, rooms=rooms(0, 21, 20.5)))       # flank: net aangezet
    d = e.update(inp(1000, outdoor=12, on_773=1, rooms=rooms(0, 21, 20.5)))
    assert d["unit_on_desired"] is None                                      # nog binnen 45 min uitstel
    d = e.update(inp(10 + 3000, outdoor=12, on_773=1, rooms=rooms(0, 21, 20.5)))
    assert d["unit_on_desired"] is False and any(p["register"] == 773 and p["value"] == 0 for p in d["planned_writes"])

def test_base_load_keeps_unit_on_when_cold_without_trv_demand():
    e = eng.Engine(eng.Settings())
    d = e.update(inp(0, outdoor=4, on_773=1, rooms=rooms(0, 21, 20.5)))
    assert d["base_load"] is True and d["unit_on_desired"] is True and d["supply_target"] == 29.0
    assert not any(p["register"] == 773 for p in d["planned_writes"])

# ---- Schrijven
wr = load("writes")

def test_fc06_frame_and_echo():
    req = bus.build_write_request(1, 769, 30)
    assert req[:6].hex(" ") == "01 06 03 01 00 1e" and bus.valid_crc(req)
    bus.parse_write_response(req, req)
    try:
        bus.parse_write_response(bus.add_crc(bytes([1, 0x86, 2])), req); assert False
    except bus.ModbusException: pass

def test_bus_refuses_registers_outside_allowlist():
    async def go():
        sent = []
        async def send(f): sent.append(f)
        b = bus.ModbusBus(send, timeout=0.05, quiet=0.0, gap=0.0)
        for slave, reg, val in ((1, 390, 10), (1, 769, 60), (2, 10, 60), (1, 286, 1)):
            try:
                await b.write_single(slave, reg, val); assert False
            except bus.ModbusError as ex:
                assert "geweigerd" in str(ex)
        assert sent == []                                 # er is niets verzonden
    asyncio.run(go())

def test_write_budget():
    g = wr.WriteGuard()
    assert g.check(1, 769, 30, 0) is None
    g.record(1, 769, 0, True)
    assert "minimaal" in g.check(1, 769, 31, 60)
    for i in range(1, 4):
        assert g.check(1, 769, 30, i * 900) is None; g.record(1, 769, i * 900, True)
    assert "uurbudget" in g.check(1, 769, 30, 3600)
    assert g.check(1, 769, 30, 3601) is None
    assert g.check(1, 390, 1, 0) == "register staat niet op de allowlist"
    assert "buiten" in g.check(2, 6, 75, 0)
    for _ in range(3): g.record(2, 6, 99999, False)
    assert g.tripped

def test_unit_off_never_blocked_by_budget():
    g = wr.WriteGuard()
    t = 0
    for _ in range(12):                                  # dagbudget starts op
        assert g.check(1, 773, 1, t) is None; g.record(1, 773, t, True, 1); t += 1800
        assert g.check(1, 773, 0, t) is None; g.record(1, 773, t, True, 0); t += 1800
    assert "dagbudget" in g.check(1, 773, 1, t)          # aanzetten geblokkeerd
    assert g.check(1, 773, 0, t) is None                 # uitzetten mag altijd

def test_hour_report_text():
    rp = load("report").HourReport()
    v = {"t_supply": 30, "compressor_running": True, "power_mode": 2, "ao_pm_energy": 100.0, "ao_hm_energy": 400.0, "dhw_top": 50, "pt_set": 50}
    d = {"outdoor_used": 4, "supply_target": 29.0, "heat_demand": True, "blocks": [], "power_mode_name": "Stil"}
    rp.reset(v); rp.sample(v, d)
    rp.action({"time": "13:05", "name": "aanvoersetpoint", "old": "28 °C", "new": "29 °C", "why": "stooklijn", "ok": True, "error": None})
    title, text, data = rp.build({**v, "ao_pm_energy": 100.5, "ao_hm_energy": 402.0}, d, True, {"laatste_uur": 1, "laatste_24u": 3})
    assert "1 wijziging" in title and "28 °C → 29 °C" in text and data["cop_uur"] == 4.0


# ---- 3.4: prijsplanner
pl = load("planner")
from datetime import datetime as _dt, timedelta as _td

def _prices(start, values, slot=3600):
    return [{"start_time": _dt.fromtimestamp(start + i * slot).isoformat(), "price": v} for i, v in enumerate(values)]

def _day_start():
    d = _dt.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return d.timestamp()

def test_planner_preheats_before_expensive_and_sets_back_in_expensive():
    t0 = _day_start()
    p = pl.PricePlanner(pl.PlanSettings())
    vals = [0.30] * 12 + [0.25, 0.25, 0.25] + [0.50] * 5 + [0.30] * 28     # 12:00-15:00 goedkoop, 15-20 duur
    p.set_prices(_prices(t0, vals), t0)
    off_cheap, why = p.raw_offset(t0 + 13.5 * 3600)
    off_exp, _ = p.raw_offset(t0 + 15.5 * 3600)
    assert off_cheap > 0.5 and "voorverwarmen" in why
    assert off_exp < 0
    assert -1.0 <= off_exp and off_cheap <= 1.5                                # binnen de band

def test_planner_negative_price_max_preheat_and_rank():
    t0 = _day_start()
    p = pl.PricePlanner(pl.PlanSettings())
    p.set_prices(_prices(t0, [0.3] * 10 + [-0.05] + [0.3] * 30), t0)
    assert p.raw_offset(t0 + 10 * 3600 + 600)[0] == 1.5
    assert p.rank_now(t0 + 10 * 3600 + 600) == 0.0

def test_planner_hold_prevents_flapping():
    t0 = _day_start() + 3600
    p = pl.PricePlanner(pl.PlanSettings())
    vals = [0.30, 0.20, 0.40, 0.20, 0.40, 0.20, 0.40] * 6                     # wild op en neer
    p.set_prices(_prices(t0 - 3600, vals, 900), t0)
    changes, last = 0, None
    for i in range(0, 4 * 3600, 60):
        o = p.update_offset(t0 + i)
        if last is not None and o != last:
            changes += 1
        last = o
    assert changes <= 4 * 60 / 45 + 1                                           # hooguit eens per 45 min

def test_planner_room_targets_night_presence_and_override():
    p = pl.PricePlanner(pl.PlanSettings())
    presets = {"comfort_temp": 20.5, "eco_temp": 19.0, "comfort_away_temp": 19.5, "eco_away_temp": 18.0}
    day = _dt.now().replace(hour=14, minute=0, second=0, microsecond=0).timestamp()
    night = _dt.now().replace(hour=2, minute=0, second=0, microsecond=0).timestamp()
    p.offset = 1.0
    assert p.room_target("k", presets, True, day, None)[0] == 21.5
    assert p.room_target("k", presets, False, day, None)[0] == 20.5
    assert p.room_target("k", presets, True, night, None)[0] == 20.0
    p.offset = -1.0
    assert p.room_target("k", presets, True, day, None)[0] == 19.5
    p.wrote("k", 19.5, day)
    tgt, why = p.room_target("k", presets, True, day + 600, 21.0)                # iemand zette 21 °C
    assert tgt is None and "handmatig" in why
    assert p.room_target("k", presets, True, day + 4 * 3600, 21.0)[0] == 19.5   # na max. 3 u weer sturen

def test_planner_learns_cooling_window():
    p = pl.PricePlanner(pl.PlanSettings())
    t = 1_000_000.0
    for i in range(0, 3 * 3600, 300):                                            # 0,5 K/u afkoelen, klep dicht
        p.learn("k", 20.0 - 0.5 * i / 3600, 0, t + i)
    assert abs(p.cool_rate["k"] - 0.5) < 0.05 and abs(p.window_h - 2.0) < 0.2
    p2 = pl.PricePlanner(pl.PlanSettings(), p.export_state())
    assert p2.cool_rate == p.cool_rate

def test_engine_dhw_uses_price_rank_and_plan_feedforward():
    e = eng.Engine(eng.Settings())
    d = e.update(inp(0, dhw_top=46, dhw_set=45, price=0.30, price_rank=0.05, plan_offset=1.0))
    assert d["dhw_setpoint_advice"] == 60.0 and d["feedforward"] == 0.5
    e = eng.Engine(eng.Settings())
    d = e.update(inp(0, dhw_top=46, dhw_set=45, price=0.30, price_rank=0.6))
    assert d["dhw_setpoint_advice"] == 45.0


def test_planner_warm_periods_bathroom():
    sch = "climate.badkamer | 21 | ma-vr 05:30-07:30, 20:00-22:30 | za-zo 08:00-10:00, 20:00-22:30"
    p = pl.PricePlanner(pl.PlanSettings(), None, sch)
    presets = {"comfort_temp": 20.5, "eco_temp": 19.0, "comfort_away_temp": 19.5, "eco_away_temp": 18.0}
    import datetime as D
    mon = D.datetime(2026, 11, 16)                                   # maandag
    sat = D.datetime(2026, 11, 14)                                   # zaterdag
    at = lambda d, h, m=0: d.replace(hour=h, minute=m).timestamp()
    p.offset = 0.0
    assert p.room_target("climate.badkamer", presets, True, at(mon, 5, 10), None)[0] == 21.0   # 20 min voorloop
    assert p.room_target("climate.badkamer", presets, True, at(mon, 6, 30), None)[0] == 21.0
    assert p.room_target("climate.badkamer", presets, True, at(mon, 7, 45), None)[0] == 20.5   # na 07:30: comfort
    assert p.room_target("climate.badkamer", presets, True, at(mon, 21, 0), None)[0] == 21.0
    assert p.room_target("climate.badkamer", presets, True, at(mon, 23, 0), None)[0] == 19.0   # nacht
    assert p.room_target("climate.badkamer", presets, True, at(sat, 6, 0), None)[0] == 19.0    # weekend nog nacht
    assert p.room_target("climate.badkamer", presets, True, at(sat, 8, 30), None)[0] == 21.0
    assert p.room_target("climate.badkamer", presets, False, at(mon, 6, 30), None)[0] == 19.5  # niemand thuis: comfort-afwezig
    assert p.room_target("climate.slaapkamer_finn", presets, True, at(mon, 6, 30), None)[0] == 20.5
    p.offset = -1.0
    tgt, why = p.room_target("climate.badkamer", presets, True, at(mon, 21, 0), None)
    assert tgt == 20.0 and "warme periode" in why                    # prijs-offset ook in warme periode
    p2 = pl.PricePlanner(pl.PlanSettings(), None, sch.replace("| 21 |", "| 21/20 |"))
    p2.offset = 0.0
    assert p2.room_target("climate.badkamer", presets, True, at(mon, 6, 30), None)[0] == 21.0
    assert p2.room_target("climate.badkamer", presets, True, at(mon, 6, 30), None, cold=True)[0] == 20.0   # koud buiten
    assert p2.room_target("climate.badkamer", presets, False, at(mon, 6, 30), None, cold=True)[0] == 19.5  # niemand thuis: geen warme periode

# ---- 3.5: meldingen, compressorstarts, tapmomenten leren, weekrapport
ins = load("insights")
import time as _time
def _wall(y, mo, d, h, mi=0):
    return _time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))

def test_alerts_modbus_once_and_recovery():
    a = ins.Alerts()
    assert a.update(0, False, False, "", False, "", []) == []
    assert a.update(9 * 60, False, False, "", False, "", []) == []
    ev = a.update(10 * 60 + 1, False, False, "", False, "", [])
    assert ev and ev[0][0] == "melding"
    assert a.update(11 * 60, False, False, "", False, "", []) == []            # niet herhalen
    assert a.update(12 * 60, True, False, "", False, "", []) == []
    ev = a.update(14 * 60 + 1, True, False, "", False, "", [])
    assert ev and ev[0][0] == "hersteld" and not a.active

def test_alerts_room_cold_waits_after_target_step():
    """V4 punt 11: 'huis koelt af' = > 1,5 K onder doel én dalend, 1 uur lang; doel omhoog gunt opwarmtijd."""
    a = ins.Alerts()
    room = lambda cur, tgt: [{"id": "climate.x", "name": "X", "current": cur, "target": tgt, "heating": True}]
    a.update(0, True, False, "", False, "", room(19.0, 19.5))
    a.update(600, True, False, "", False, "", room(18.9, 21.0))                 # doel omhoog: tijd gunnen
    assert a.update(1200, True, False, "", False, "", room(19.3, 21.0)) == []   # stijgt: geen melding
    t, cur, ev = 1200, 19.3, []
    while t < 1200 + 3 * 3600 and not ev:
        t += 600
        cur -= 0.05                                                              # koelt langzaam af
        ev = a.update(t, True, False, "", False, "", room(cur, 21.0))
    assert ev and "koelt af" in ev[0][1] and ev[0][2] == "climate.x" or ev[0][2] == "cold:climate.x", ev
    off = [{"id": "climate.y", "name": "Y", "current": 15, "target": 20, "heating": False}]
    a.update(0, True, False, "", False, "", off)
    assert a.update(9000, True, False, "", False, "", off) == []
    fr = a.frost(0, {"aanvoer": 6.0, "X": 19.0})
    assert fr == [] and a.frost(301, {"aanvoer": 6.0})[0][2] == "frost"


def test_cycle_counter_starts():
    c = ins.CycleCounter()
    t = _wall(2026, 11, 16, 10)
    seq = [(0, True), (600, False), (630, True), (900, False), (1000, True), (1600, False), (1800, True)]
    n = sum(c.update(on, t + dt) for dt, on in seq)
    assert n == 2, n                     # 30 s uit telt niet als nieuwe start
    assert c.last_hour(t + 1800) == 2 and len(c.runs) >= 2

def test_dhw_learner_learns_and_preheats_cheapest():
    L = ins.DhwLearner()
    d0 = _wall(2026, 11, 2, 0)                             # maandag
    L.first = d0
    for day in range(14):
        base = d0 + day * 86400
        if _time.localtime(base).tm_wday >= 5:
            continue
        t = base + 7 * 3600                                # 07:00 douchen, onderin snel 6 K omlaag
        L._hist.clear()
        for k, (top, bot) in enumerate([(52, 50), (52, 48), (51, 46), (50, 44)]):
            L.observe(t + k * 300, top, bot, False)
    assert len(L.events) == 10, len(L.events)
    now = d0 + 14 * 86400 + 2 * 3600                       # maandag 02:00
    assert L.windows(now)["werkdag"] == ["07:00–07:30"], L.windows(now)
    assert L.next_usage(now) == d0 + 14 * 86400 + 7 * 3600
    cheap = lambda a, b: 0.10 if a >= now + 3600 and b <= now + 3 * 3600 else 0.30
    need, why = L.need(now, 46, 5, 60, cheap)                # 01:00 is nog te vroeg (6 u vooruit)
    assert need is None and "03:00" in why, why
    need, why = L.need(now + 3600, 46, 5, 60, cheap)
    assert need == 52 and "07:00" in why, (need, why)
    need, why = L.need(now + 3600 + 600, 51.0 + 2, 5, 60, cheap)    # opgewarmd -> los
    assert need is None, why
    assert L.need(now, 56, 5, 60, cheap)[0] is None          # warm genoeg, niets nodig

def test_engine_dhw_need_raises_setpoint():
    s = eng.Settings(); e = eng.Engine(s)
    base = dict(now=1000.0, wall=1e9, outdoor=5.0, rooms=[], dhw_top=46, dhw_set=45, price=0.30, price_rank=0.8)
    d = e.update(eng.Inputs(**base))
    assert d["dhw_setpoint_advice"] == s.dhw_floor
    d = e.update(eng.Inputs(**{**base, "now": 1060.0, "dhw_need": 52, "dhw_need_reason": "tapmoment 07:00"}))
    assert d["dhw_setpoint_advice"] == 52 and "07:00" in d["dhw_reason"]

def test_week_stats_savings_and_comfort():
    w = ins.WeekStats(); t = _wall(2026, 11, 9, 19)
    w.reset(t, {"ao_pm_energy": 100.0, "ao_hm_energy": 300.0, "pt_pm_energy": 10.0})
    room = [{"id": "climate.a", "name": "A", "current": 20.0, "target": 20.0, "heating": True}]
    for k in range(1, 13):                                 # 1 uur, 2 kW bij goedkoop, 0 bij duur
        cheap = k <= 6
        w.sample(t + k * 300, room, 2000 if cheap else 0, 0.10 if cheap else 0.40, {})
    c = ins.CycleCounter(); L = ins.DhwLearner()
    title, text, data = w.build(t + 3600, {"ao_pm_energy": 110.0, "ao_hm_energy": 340.0, "pt_pm_energy": 11.0}, c, L, 50, 3.0)
    assert data["cop_week"] == 4.0 and data["kamers"]["climate.a"]["binnen_pct"] == 100, data["kamers"]
    assert abs(data["kosten"] - 0.10) < 0.01 and data["besparing"] > 0.14, data
    assert "bespaard" in text

def test_bit_command_only_touches_bit4_of_816():
    w = load("writes")
    assert w.bit_write_value(1, 816, 0x0400, 1 << 4, True) == 0x0410        # bit 10 blijft staan
    assert w.bit_write_value(1, 816, 0x0410, 1 << 4, False) == 0x0400
    for bad in (1 << 13, 1 << 5, 0x0030):
        try:
            w.bit_write_value(1, 816, 0x0400, bad, True); raise SystemExit("mocht niet")
        except ValueError:
            pass
    try:
        w.bit_write_value(1, 817, 0, 1, True); raise SystemExit("mocht niet")
    except ValueError:
        pass

if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try: fn(); print("PASS", name)
            except Exception as ex:
                fails += 1; print("FAIL", name, repr(ex))
    sys.exit(1 if fails else 0)

def test_room_max_caps_bedrooms_and_overrides():
    p = pl.PricePlanner(pl.PlanSettings(room_max=20.0), capped=["climate.slaapkamer"])
    p.offset = 1.5
    presets = {"comfort_temp": 20.5, "eco_temp": 19.0}
    noon = __import__("time").mktime((2026, 11, 16, 12, 0, 0, 0, 0, -1))
    t, why = p.room_target("climate.slaapkamer", presets, True, noon, None)
    assert t == 20.0 and "maximum" in why
    t2, _ = p.room_target("climate.woonkamer", presets, True, noon, None)
    assert t2 == 22.0
    p.wrote("climate.slaapkamer", 20.0, noon - 600)              # handmatig naar 22: toch begrensd
    t3, why3 = p.room_target("climate.slaapkamer", presets, True, noon, 22.0)
    assert t3 == 20.0
    p.wrote("climate.slaapkamer", 20.0, noon - 600)              # handmatig naar 19 (onder max) blijft gerespecteerd
    t4, why4 = p.room_target("climate.slaapkamer", presets, True, noon, 19.0)
    assert t4 is None and "handmatig" in why4

def test_vacation_fixes_dhw_and_ignores_usage_need():
    e = eng.Engine(eng.Settings())
    d = e.update(inp(0, outdoor=5.0, price=0.10, dhw_need=55.0, dhw_need_reason="tapmoment", vacation=True))
    assert d["dhw_setpoint_advice"] == 45.0 and d["dhw_reason"] == "vakantiemodus"
    e = eng.Engine(eng.Settings())
    d = e.update(inp(0, outdoor=5.0, price=0.10, dhw_need=55.0, dhw_need_reason="tapmoment"))
    assert d["dhw_setpoint_advice"] >= 55.0

def test_vacation_base_load_only_when_freezing():
    r = rooms(0, 20.0, 17.0)                                   # alle kamers boven doel, kleppen dicht
    e = eng.Engine(eng.Settings())
    assert e.update(inp(0, outdoor=8.0, rooms=r))["base_load"] is True
    e = eng.Engine(eng.Settings())
    assert e.update(inp(0, outdoor=8.0, rooms=r, vacation=True))["base_load"] is False
    e = eng.Engine(eng.Settings())
    assert e.update(inp(0, outdoor=1.0, rooms=r, vacation=True))["base_load"] is True

def test_v4_plan_steers_on_off_and_supply():
    e = eng.Engine(eng.Settings(keep_on_below=-10, curve_start=34, min_on_min=30))
    # rooms warm genoeg (gewone regeling zou niet stoken), plan zegt: aan op 28 °C
    d = run(e, 0, 20 * 60, rooms=rooms(0, 20.6, 20.5), plan_on=True, plan_supply=28.0)
    assert d["v4_steer"] and d["unit_on_desired"] is True and d["supply_target"] == 28.0
    w = [p for p in d["planned_writes"] if p["register"] == 773]
    assert w and w[0]["value"] == 1
    # plan zegt uit: na minimale looptijd uit, ook al zit een kamer iets onder doel
    d = run(e, 20 * 60, 60 * 60, rooms=rooms(80, 20.2, 20.5), plan_on=False, plan_supply=None, on_773=1, f_comp=30)
    assert d["unit_on_desired"] is False
    # bijsturing/offset leren niet terwijl het plan stuurt
    assert e.trim == 0.0 and e.offset == 0.0

def test_v4_plan_supply_clamped_and_dhw_support_wins():
    e = eng.Engine(eng.Settings(keep_on_below=-10, max_supply=45, min_supply=25, dhw_source_supply=30))
    d = run(e, 0, 120, plan_on=True, plan_supply=20.0)
    assert d["supply_target"] == 25.0
    d = run(e, 120, 240, plan_on=False, plan_supply=None, pomp_t_power_w=900, t_source_in=10)
    assert d["source_support"] and d["unit_on_desired"] is True and d["supply_target"] >= 30


def test_expensive_power_blocks_heating_unless_room_below_floor():
    e = eng.Engine(eng.Settings())
    cold = rooms(100, 18.0, 20.5)                                   # 2,5 K tekort, klep open
    d = e.update(inp(0, rooms=cold, price=0.25))
    assert d["supply_target"] is not None
    d = e.update(inp(60, rooms=cold, price=1.26))
    assert d["supply_target"] is None and any("niet stoken" in n for n in d["notes"])
    assert d["dhw_setpoint_advice"] == 45 and "40" in d["dhw_reason"]
    d = e.update(inp(120, rooms=rooms(100, 15.5, 20.5), price=1.26))  # kamer onder 16: toch, zo laag mogelijk
    assert d["supply_target"] is not None


def test_freeze_ends_when_room_keeps_cooling_after_target_change():
    """Na een doelwijziging niet eindeloos bevriezen als de kamer niet opwarmt (slaapkamer groot 2 K onder doel)."""
    e = eng.Engine(eng.Settings())
    run(e, 0, 6 * 3600, rooms=rooms(70, 19.5, 19.5))
    t, cur, d = 6 * 3600, 19.4, None
    for i in range(8):                                                   # 4 uur: kamer zakt verder, klep open
        d = run(e, t, t + 30 * 60, rooms=rooms(100, cur, 20.5))
        t += 30 * 60 + 60
        cur -= 0.1
    assert d["trim"] > 0 and "doelwijziging" not in d["trim_reason"], d["trim_reason"]


# ---- V4 beta17: tapwater lift mee, minimale looptijd volmaken, uit na eigen stop
WARM = lambda: rooms(0, 21.0, 20.5)
RIDE = dict(keep_on_below=-10, curve_start=34, dhw_max=50)

def test_run_keeps_setpoint_until_min_runtime_after_source_support():
    """14-12 23:44: bronondersteuning klaar na 14 min -> setpoint 30→25 → unit sloeg af. Nu: 30 min volmaken."""
    e = eng.Engine(eng.Settings(**RIDE))
    kw = dict(outdoor=10.0, rooms=WARM(), on_773=1, set_769=30)
    run(e, 0, 1200, f_comp=0, **{**kw, "on_773": 0, "t_supply": 18})
    d = run(e, 1200, 1200 + 12 * 60, f_comp=40, t_supply=27, pomp_t_power_w=350, t_source_in=16, **kw)
    assert d["source_support"] and d["supply_target"] == 30.0
    d = run(e, 1200 + 12 * 60, 1200 + 29 * 60, f_comp=30, t_supply=29, pomp_t_power_w=3, t_source_in=27, **kw)
    assert d["run_keep"] and d["supply_target"] == 30.0 and d["unit_on_desired"] is None
    assert not d["planned_writes"] or all(p["register"] not in (769, 773) for p in d["planned_writes"])
    d = run(e, 1200 + 30 * 60, 1200 + 32 * 60, f_comp=30, t_supply=29, pomp_t_power_w=3, t_source_in=27, **kw)
    assert d["run_keep"] is False and d["unit_on_desired"] is False

def test_run_keep_ignores_old_high_setpoint_and_expensive_power():
    e = eng.Engine(eng.Settings(**RIDE))
    d = run(e, 0, 300, outdoor=10.0, rooms=WARM(), on_773=1, set_769=38, f_comp=40, t_supply=22)
    assert d["supply_target"] == 29.0 and d["run_keep"] is False       # nooit terug naar het oude setpoint van 38
    d = e.update(inp(400, outdoor=10.0, rooms=WARM(), on_773=1, set_769=38, f_comp=40, t_supply=33))
    assert d["supply_target"] == 34.0                                        # net genoeg om door te draaien
    d = e.update(inp(430, outdoor=10.0, rooms=WARM(), on_773=1, set_769=38, f_comp=40, t_supply=33, price=0.80))
    assert d["run_keep"] is False and d["supply_target"] == 29.0             # dure stroom: niet volmaken
    d = e.update(inp(460, outdoor=10.0, rooms=WARM(), on_773=1, set_769=30, f_comp=40, t_supply=29, defrost=True))
    assert d["run_keep"] is False

def test_unit_off_when_compressor_already_stopped_itself():
    e = eng.Engine(eng.Settings(**RIDE))
    kw = dict(outdoor=10.0, rooms=WARM(), set_769=29)
    run(e, 0, 1200, on_773=0, f_comp=0, **kw)
    d = e.update(inp(1200, on_773=1, f_comp=0, **kw))                         # net aan, compressor nog niet gestart
    assert "minimale looptijd" in d["blocks"]
    run(e, 1230, 1230 + 14 * 60, on_773=1, f_comp=30, **kw)
    d = e.update(inp(1230 + 14 * 60, on_773=1, f_comp=0, **kw))               # zelf gestopt na 14 min, geen vraag
    assert any(p["register"] == 773 and p["value"] == 0 for p in d["planned_writes"]), d["blocks"]
    e = eng.Engine(eng.Settings(**RIDE))                                      # ontdooien is geen stop
    run(e, 0, 1200, on_773=0, f_comp=0, **kw); run(e, 1200, 2000, on_773=1, f_comp=30, **kw)
    d = e.update(inp(2010, on_773=1, f_comp=0, defrost=True, **kw))
    assert not any(p["register"] == 773 for p in d["planned_writes"])

def test_source_hold_finishes_dhw_and_is_limited():
    e = eng.Engine(eng.Settings(**RIDE))
    kw = dict(outdoor=10.0, on_773=1, f_comp=30, t_supply=29, t_source_in=26)
    run(e, 0, 3600, rooms=rooms(80, 19.5, 20.5), set_769=33, **kw)
    d = run(e, 3600, 3600 + 1800, rooms=WARM(), set_769=33, pomp_t_power_w=350, **kw)
    assert d["heat_demand"] is False and d["source_hold"] and d["unit_on_desired"] is True and d["supply_target"] == 30.0
    d2 = e.update(inp(3600 + 1830, rooms=WARM(), set_769=30, pomp_t_power_w=3, **kw))
    assert d2["source_hold"] is False and d2["unit_on_desired"] is False      # Pomp T klaar: meteen uit
    e.update(inp(6000, rooms=WARM(), set_769=30, pomp_t_power_w=350, **kw))
    d = e.update(inp(6030, rooms=WARM(), set_769=30, pomp_t_power_w=350, **{**kw, "f_comp": 0}))
    assert d["source_hold"] and d["unit_on_desired"] is True                    # unit pauzeert zelf even: aan laten
    d = run(e, 6060, 6000 + 121 * 60, rooms=WARM(), set_769=30, pomp_t_power_w=350, **kw)
    assert d["source_hold"] is False                                          # nooit langer dan 2 uur
    e = eng.Engine(eng.Settings(**RIDE)); run(e, 0, 2400, rooms=WARM(), set_769=30, pomp_t_power_w=350, **kw)
    assert e.update(inp(2430, rooms=WARM(), set_769=30, pomp_t_power_w=350, price=0.80, **kw))["source_hold"] is False

def test_dhw_rides_along_with_heating_run():
    e = eng.Engine(eng.Settings(**RIDE))
    kw = dict(outdoor=8.0, pt_restart_diff=5.0, price=0.25)
    idle = dict(rooms=WARM(), f_comp=0, on_773=0)
    d = run(e, 0, 3600, price_rank=0.05, dhw_bottom=44, **idle, **kw)         # gunstig, maar unit staat stil
    assert d["dhw_setpoint_advice"] == 45.0 and "wacht op een stookbeurt" in d["dhw_reason"]
    heat = dict(rooms=rooms(80, 19.5, 20.5), f_comp=35, on_773=1, t_supply=28)
    d = run(e, 3600, 3600 + 9 * 60, price_rank=0.05, dhw_bottom=44, **heat, **kw)
    assert d["dhw_setpoint_advice"] == 45.0                                   # kring nog niet warm
    d = run(e, 3600 + 9 * 60, 3600 + 12 * 60, price_rank=0.05, dhw_bottom=44, **heat, **kw)
    assert d["dhw_setpoint_advice"] == 50.0 and any(p["register"] == 6 and p["value"] == 50 for p in d["planned_writes"])
    t = 3600 + 12 * 60                                                        # laden, ook als het uur minder gunstig wordt
    d = run(e, t, t + 2400, price_rank=0.9, dhw_bottom=47, dhw_set=50, pomp_t_power_w=350, **heat, **kw)
    assert d["dhw_setpoint_advice"] == 50.0
    d = run(e, t + 2400, t + 2700, price_rank=0.05, dhw_bottom=49, dhw_set=50, pomp_t_power_w=3, **heat, **kw)
    assert d["dhw_setpoint_advice"] == 45.0                                   # klaar: terug, zodat hij niet los start

def test_dhw_ride_only_when_needed_and_fallbacks():
    heat = dict(outdoor=8.0, rooms=rooms(80, 19.5, 20.5), f_comp=35, on_773=1, t_supply=28, pt_restart_diff=5.0)
    def adv(settings=None, **kw):
        return run(eng.Engine(eng.Settings(**{**RIDE, **(settings or {})})), 0, 1800, **{**heat, **kw})["dhw_setpoint_advice"]
    assert adv(price_rank=0.05, dhw_bottom=47) == 45.0                        # nog warm: zou toch niet starten
    assert adv(price_rank=0.5, dhw_bottom=44) == 45.0                         # gewoon uur en nog niet bijna nodig
    assert adv(price_rank=0.5, dhw_bottom=42) == 50.0                         # straks toch nodig: nu meeliften
    assert adv(price_rank=0.9, dhw_bottom=42) == 45.0                         # niet in het duurste kwart
    assert adv(price_rank=0.5, dhw_bottom=42, price=0.80) == 45.0             # niet boven de prijsgrens
    assert adv(price_rank=0.05, dhw_bottom=None) == 50.0                      # geen meting onderin: oude gedrag
    assert adv({"dhw_ride": 0}, price_rank=0.05, dhw_bottom=47) == 50.0       # schakelaar uit: oude gedrag
    assert adv(price_rank=0.5, dhw_bottom=42, vacation=True) == 45.0
    assert adv(price=-0.05, dhw_bottom=47, f_comp=0) == 70.0                  # negatieve prijs: niet wachten
    assert adv(price_rank=0.5, dhw_bottom=47, dhw_need=50.0) == 50.0          # geleerd tapmoment gaat voor
    assert adv(outdoor=20.0, price_rank=0.05, dhw_bottom=47, f_comp=0, on_773=0) == 50.0   # zomer: geen stookbeurten

def test_dhw_ride_gives_up_and_survives_restart():
    e = eng.Engine(eng.Settings(**RIDE))
    kw = dict(outdoor=8.0, rooms=rooms(80, 19.5, 20.5), on_773=1, t_supply=28, pt_restart_diff=5.0, price_rank=0.05)
    assert run(e, 0, 720, f_comp=35, dhw_bottom=44, **kw)["dhw_setpoint_advice"] == 50.0
    d = e.update(inp(750, f_comp=0, dhw_bottom=44, **kw))                     # stookbeurt voorbij voor Pomp T startte
    assert d["dhw_setpoint_advice"] == 45.0
    e = eng.Engine(eng.Settings(**RIDE))                                      # HA herstart midden in een beurt
    d = e.update(inp(0, f_comp=35, dhw_bottom=46, dhw_set=50, pomp_t_power_w=350, **kw))
    assert d["dhw_setpoint_advice"] == 50.0

def test_run_state_label_follows_compressor():
    b12, b8, b13 = 1 << 12, 1 << 8, 1 << 13
    assert regs.run_state_text(b12, True) == "Draait" and regs.run_state_text(0, True) == "Draait"
    assert regs.run_state_text(b12, False) == "Constante-temperatuurstop"
    assert regs.run_state_text(b12 | b8, True) == "Ontdooien" and regs.run_state_text(b12 | b13, True) == "Storingsstop"
    assert regs.run_state_text(0, False) == "Uit/standby" and regs.run_state_text(None, True) == "onbekend"


def test_dhw_waits_while_heat_pump_in_restart_pause():
    e = eng.Engine(eng.Settings(keep_on_below=-10))
    cold = rooms(100, 18.5, 20.5)
    for t in range(0, 1800, 30):                          # warmtevraag, compressor draait, tapwater normaal
        d = e.update(inp(t, rooms=cold, f_comp=40, price_rank=0.6))
    assert d["heat_demand"] is True and d["dhw_setpoint_advice"] == 45.0
    d = e.update(inp(1830, rooms=cold, f_comp=0, price_rank=0.6))       # warmtepomp stopt (overshoot)
    d = e.update(inp(1860, rooms=cold, f_comp=0, price_rank=0.05))      # nu gunstig moment, maar pauze
    assert d["dhw_setpoint_advice"] == 45.0
    d = e.update(inp(1890, rooms=cold, f_comp=35, price_rank=0.05))     # draait weer: nu ophogen
    assert d["dhw_setpoint_advice"] == 60.0


def test_dhw_pause_ends_after_wait_and_ignores_no_demand():
    e = eng.Engine(eng.Settings(keep_on_below=-10))
    cold = rooms(100, 18.5, 20.5)
    for t in range(0, 1800, 30):
        e.update(inp(t, rooms=cold, f_comp=40, price_rank=0.6))
    e.update(inp(1830, rooms=cold, f_comp=0, price_rank=0.6))
    d = e.update(inp(1830 + 21 * 60, rooms=cold, f_comp=0, price_rank=0.05))
    assert d["dhw_setpoint_advice"] == 60.0


def test_block_limit_from_coordinator_overrides_fixed_limit():
    s = eng.Settings(keep_on_below=-10)
    cold = rooms(100, 18.5, 20.5)
    e = eng.Engine(s)
    for t in range(0, 1800, 30):                          # iemand thuis, € 0,45 < 0,50: stoken
        d = e.update(inp(t, rooms=cold, price=0.45, block_limit=0.50, block_given=True))
    assert d["heat_demand"] and d["supply_target"] is not None
    e = eng.Engine(s)
    for t in range(0, 1800, 30):                          # niemand thuis, € 0,45 is een duurste uur: niet stoken
        d = e.update(inp(t, rooms=cold, price=0.45, block_limit=0.40, block_given=True))
    assert d["supply_target"] is None
