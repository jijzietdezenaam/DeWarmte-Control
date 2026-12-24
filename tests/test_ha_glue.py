"""Rooktest van de HA-laag met een nep-Home Assistant: python3 tests/test_ha_glue.py"""
import asyncio, dataclasses, importlib.util, os, sys, types, time
from datetime import datetime, timezone

def mod(name, **attrs):
    m = types.ModuleType(name); m.__dict__.update(attrs); sys.modules[name] = m; return m

# ---- stubs
class _Base:
    def __init__(self, *a, **k): pass
@dataclasses.dataclass(frozen=True, kw_only=True)
class _Desc:
    key: str; name: str | None = None; device_class: object = None; state_class: object = None; native_unit_of_measurement: str | None = None; entity_category: object = None; icon: str | None = None
class _E:
    class _C:
        def __getattr__(s, n): return n
    TEMPERATURE=FREQUENCY=POWER=ENERGY=MEASUREMENT=TOTAL_INCREASING=RUNNING=PROBLEM=CONNECTIVITY=VOLTAGE=CURRENT="x"
mod("homeassistant"); mod("homeassistant.components"); mod("homeassistant.helpers")
published = []
subs = {}
async def async_subscribe(hass, topic, cb, qos=0, encoding="utf-8"): subs[topic] = cb; return lambda: None
retained = []
async def async_publish(hass, topic, payload, qos=0, retain=False):
    if topic != "dr164/down": retained.append((topic, payload, retain)); return
    published.append(payload); await DEV(payload)
mod("homeassistant.components.mqtt", async_subscribe=async_subscribe, async_publish=async_publish)
sys.modules["homeassistant.components"].mqtt = sys.modules["homeassistant.components.mqtt"]
mod("homeassistant.config_entries", ConfigEntry=_Base, ConfigFlow=type("CF", (), {"__init_subclass__": classmethod(lambda cls, **k: None)}), OptionsFlow=_Base)
mod("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
class Store:
    def __init__(s, *a): pass
    async def async_load(s): return None
    async def async_save(s, d): pass
    def async_delay_save(s, f, d=0): pass
mod("homeassistant.helpers.storage", Store=Store)
class DUC:
    def __init__(s, hass, logger, name=None, config_entry=None, update_interval=None): s.hass = hass
    def __class_getitem__(c, i): return c
    async def async_shutdown(s): pass
    def async_update_listeners(s): pass
class CE:
    def __init__(s, coordinator): s.coordinator = coordinator
mod("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=DUC, CoordinatorEntity=CE)
mod("homeassistant.helpers.entity", DeviceInfo=dict)
mod("homeassistant.helpers.entity_registry", async_get=lambda hass: None)
sys.modules["homeassistant.helpers"].entity_registry = sys.modules["homeassistant.helpers.entity_registry"]
notes = []
mod("homeassistant.components.persistent_notification", async_create=lambda hass, msg, title=None, notification_id=None: notes.append((notification_id, title, msg)))
sys.modules["homeassistant.components"].persistent_notification = sys.modules["homeassistant.components.persistent_notification"]
timers = []
mod("homeassistant.helpers.event", async_track_time_change=lambda hass, cb, **kw: timers.append((cb, kw)) or (lambda: None),
    async_track_state_change_event=lambda hass, ents, cb: (lambda: None))
mod("homeassistant.components.switch", SwitchEntity=_Base)
mod("homeassistant.components.select", SelectEntity=_Base)
mod("homeassistant.components.text", TextEntity=_Base)
mod("homeassistant.components.button", ButtonEntity=_Base)
mod("homeassistant.components.number", NumberEntity=_Base, NumberMode=_E._C())
class HAErr(Exception): pass
mod("homeassistant.exceptions", HomeAssistantError=HAErr, ConfigEntryNotReady=HAErr)
class _Flag(int):
    def __or__(s, o): return _Flag(int(s) | int(o))
class _HV:
    HEAT, OFF, HEATING, IDLE = "heat", "off", "heating", "idle"
mod("homeassistant.components.climate", ClimateEntity=_Base, HVACMode=_HV, HVACAction=_HV,
    ClimateEntityFeature=types.SimpleNamespace(TARGET_TEMPERATURE=_Flag(1), PRESET_MODE=_Flag(16), TURN_ON=_Flag(256), TURN_OFF=_Flag(128)))
mod("homeassistant.const", ATTR_TEMPERATURE="temperature", EntityCategory=_E._C(), PERCENTAGE="%", UnitOfEnergy=_E._C(), UnitOfFrequency=_E._C(), UnitOfPower=_E._C(), UnitOfTemperature=_E._C())
mod("homeassistant.components.sensor", SensorDeviceClass=_E, SensorStateClass=_E, SensorEntity=_Base, SensorEntityDescription=_Desc)
mod("homeassistant.components.binary_sensor", BinarySensorDeviceClass=_E, BinarySensorEntity=_Base, BinarySensorEntityDescription=_Desc)

PKG = os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte")
pkg = types.ModuleType("dewarmte"); pkg.__path__ = [PKG]; sys.modules["dewarmte"] = pkg
def load(n):
    spec = importlib.util.spec_from_file_location(f"dewarmte.{n}", os.path.join(PKG, f"{n}.py"))
    m = importlib.util.module_from_spec(spec); sys.modules[f"dewarmte.{n}"] = m; spec.loader.exec_module(m); return m
bus, regs, const, eng = load("bus"), load("registers"), load("const"), load("engine")
load("params"); load("writes"); load("report"); load("obslog"); coord = load("coordinator"); sens = load("sensor"); binm = load("binary_sensor")
rooms_m = load("rooms"); clim = load("climate"); sw = load("switch"); btn = load("button"); num = load("number"); schema = load("schema"); dash = load("dashboard")
import yaml

# ---- nep-DR164 met de echte registerwaarden
SUN = {0: 4096, 25: 16448, 26: 161, 33: 65535, 34: 65535, 39: 60, 64: 39, 74: 9, 79: 22, 80: 23, 89: 65486,
       769: 28, 772: 1, 773: 1, 775: 2}
PT = {52: 45, 53: 45, 56: 22, 58: 21, 60: 0, 6: 45, 1: 1}
HM14 = {4: 0, 5: 2090, 6: 0, 7: 2049, 8: 0, 9: 41, 12: 0, 13: 7006, 14: 0, 15: 33}
PM5 = {12: 2316, 13: 224, 14: 390, 16: 753, 17: 5002}
PM7 = {12: 2290, 13: 144, 14: 318}
MAPS = {1: SUN, 2: PT, 14: HM14, 5: PM5, 7: PM7}
HOLES = {(1, 281), (2, 5)}
writes = []                    # registers die niet antwoorden (exception)
async def DEV(frame):
    slave, start, count = frame[0], int.from_bytes(frame[2:4], "big"), int.from_bytes(frame[4:6], "big")
    cb = subs["dr164/up"]
    class M: pass
    m = M()
    if slave not in MAPS:                               # slave 16 antwoordt niet -> time-out
        return
    if frame[1] == 6:                                   # FC06: register zetten en echo terugsturen
        MAPS[slave][start] = count; writes.append((slave, start, count)); m.payload = bytes(frame); cb(m); return
    if any((slave, a) in HOLES for a in range(start, start + count)):
        m.payload = bus.add_crc(bytes([slave, 0x83, 2]))
    else:
        w = b"".join(MAPS[slave].get(a, 0).to_bytes(2, "big") for a in range(start, start + count))
        m.payload = bus.add_crc(bytes([slave, 3, 2 * count]) + w)
    cb(m)

class St:
    def __init__(s, state, **attrs): s.state, s.attributes, s.last_updated = state, attrs, datetime.now(timezone.utc)
class States:
    def __init__(s): s.d = {}
    def get(s, e): return s.d.get(e)
    def async_entity_ids(s, domain=None):
        return [e for e in s.d if domain is None or e.startswith(domain + ".")]
class Hass:
    dead = set()
    def async_create_task(s, coro, name=None):
        assert asyncio.iscoroutine(coro), coro            # zoals HA: alleen coroutines
        return asyncio.ensure_future(coro)
    states = States(); config = types.SimpleNamespace(path=lambda p: "/tmp/dw_obs_test", latitude=52.16, longitude=6.41)
    def async_add_executor_job(s, f, *a):
        fut = asyncio.get_running_loop().create_future(); fut.set_result(f(*a)); return fut
    class services:
        calls = []
        @staticmethod
        def has_service(domain, svc): return (domain, svc) == ("tibber", "get_prices")
        @staticmethod
        async def async_call(domain, svc, data, blocking=False, return_response=False):
            Hass.services.calls.append((domain, svc, data))
            if (domain, svc) == ("tibber", "get_prices"):
                import datetime as _d
                h0 = time.time() - time.time() % 3600
                rows = [{"start_time": _d.datetime.fromtimestamp(h0 + i * 900).isoformat(),
                         "price": 0.20 if i < 4 else 0.50} for i in range(-8, 96)]
                return {"prices": {"Thuis": rows}}
            if (domain, svc) == ("climate", "set_temperature"):
                Hass.states.d[data["entity_id"]].attributes["temperature"] = data["temperature"]
            if (domain, svc) == ("number", "set_value"):
                if data["entity_id"] in Hass.dead:
                    raise HAErr("MAC_NO_ACK")
                Hass.states.d[data["entity_id"]].state = str(data["value"])
            if domain == "fan":
                st = Hass.states.d[data["entity_id"]]
                st.state = "on" if svc == "set_percentage" else "off"; st.attributes["percentage"] = data.get("percentage", 0)
class Entry:
    data = {"up_topic": "dr164/up", "down_topic": "dr164/down", "rooms": ["climate.a", "climate.b", "climate.woonkamer"],
            "outdoor_entity": "sensor.buiten", "price_entity": "sensor.prijs", "notify_service": "notify.mobile_app_test"}
    options = {}; entry_id = "abc"

async def main():
    h = Hass()
    h.states.d = {
        "climate.a": St("heat", friendly_name="Badkamer", current_temperature=19.4, temperature=20.5, valve_open_percent=55,
                        preset_temperatures={"comfort_temp": 20.5, "eco_temp": 19.0, "comfort_away_temp": 19.5, "eco_away_temp": 18.0}),
        "climate.b": St("heat", friendly_name="Finn", current_temperature=20.6, temperature=20.5, valve_open_percent=0,
                        preset_temperatures={"comfort_temp": 18.5, "eco_temp": 17.5}),
        "climate.woonkamer": St("off", friendly_name="Woonkamer", current_temperature=None, temperature=None, valve_open_percent=0),
        "sensor.buiten": St("1.5"), "sensor.prijs": St("0.23")}
    # kortere time-outs zodat de test snel loopt
    c = coord.DeWarmteCoordinator(h, Entry())
    c.bus = bus.ModbusBus(c._send, timeout=0.1, quiet=0.02, gap=0.0)
    await c.async_setup()
    data = await c._async_update_data()
    assert data["d"]["dhw_setpoint_advice"] == 45.0 and "stookbeurt" in data["d"]["dhw_reason"]   # tapwater wacht
    c.engine._run_since = time.monotonic() - 11 * 60                         # compressor draait al 11 min: liften
    for i in range(3):
        data = await c._async_update_data()
        await asyncio.sleep(0)
    d, v, s = data["d"], data["v"], data["s"]
    assert v["t_supply"] == 23 and v["set_heating"] == 31 and v["power_mode"] == 0   # 30,25 + 0,75 preset-correctie; 1,5 °C = Normaal (3.5.5)
    assert s[16]["ok"] is False and s[1]["ok"] is True and d["blocks"] == []   # slave 16 stuk blokkeert niets
    assert (1, 281) not in [(k[0], k[1]) for k in c._raw]                    # gat in register blijft ontbreken
    assert d["outdoor_used"] == 1.5 and d["season_heating"] is True
    n = 0
    for desc in sens.SENSORS:
        val = desc.value_fn(data); n += 1
        if desc.attrs_fn: desc.attrs_fn(data)
        assert val is None or isinstance(val, (int, float, str, bool)), desc.key
    for desc in binm.BINARIES:
        assert desc.value_fn({**data, "c": c}) in (True, False, None), desc.key
    # schrijven: alleen toegestane registers, met echo bevestigd
    assert sorted(writes) == [(1, 769, 31), (1, 775, 0), (2, 6, 60)], writes           # goedkoopste uur: boiler naar 60
    assert c._raw[(1, 769)][0] == 31 and len(c.actions) >= 3 and all(a["ok"] for a in c.actions), c.actions
    # prijsplanner: nu goedkoop, straks duur -> voorverwarmen, kamerdoelen via climate.set_temperature
    assert c.planner.offset == 1.5 and d["feedforward"] == 0.75
    night = c.planner.block(time.time()) == "nacht"
    assert h.states.d["climate.a"].attributes["temperature"] == (19.0 if night else 20.5) + 1.5
    assert h.states.d["climate.b"].attributes["temperature"] == (17.5 if night else 18.5) + 1.5
    info = c.plan_info(); assert info["actief"] and len(info["planning"]) >= 20 and "climate.woonkamer" in info["kamers"]
    assert {(f[0], int.from_bytes(f[2:4], "big")) for f in published if f[1] == 6} <= set(load("writes").ALLOWED)
    assert all(f[1] in (3, 6) for f in published)
    # schakelaar uit -> geen writes meer
    await c.async_set_control(False, "test"); MAPS[1][769] = 25
    for _ in range(2): await c._async_update_data()
    assert len(writes) == 3
    lw = c.planner.last_written["climate.a"]; c.planner.last_written["climate.a"] = (lw[0], lw[1] - 300)
    h.states.d["climate.a"].attributes["temperature"] = 21.0                  # gebruiker past zelf aan
    c._last_plan = 0; await c._async_update_data()
    assert h.states.d["climate.a"].attributes["temperature"] == 21.0          # regeling uit: niets overschreven
    await c.async_set_control(True)
    c._last_plan = 0; await c._async_update_data()
    assert h.states.d["climate.a"].attributes["temperature"] == 21.0          # handmatige wijziging gerespecteerd
    assert "handmatig" in c.plan_rooms["climate.a"]["reden"]
    # vakantiemodus: alle kamers naar 17 °C (ook over handmatig heen), boiler 45 °C
    await c.async_set_vacation(True)
    c._last_plan = 0; dv = await c._async_update_data()
    assert h.states.d["climate.a"].attributes["temperature"] == 17.0
    assert h.states.d["climate.b"].attributes["temperature"] == 17.0
    assert dv["d"]["dhw_setpoint_advice"] == 45.0 and c.plan_info()["vakantiemodus"]
    await c.async_set_vacation_return(time.time() + 3 * 3600)            # binnen de opwarmtijd (6 u): weer normaal
    c._last_plan = 0; await c._async_update_data()
    assert not c.vacation_active(time.time()) and c.vacation_on
    assert h.states.d["climate.a"].attributes["temperature"] > 17.0
    await c.async_set_vacation_return(time.time() - 1)                   # terugkomstmoment voorbij: vanzelf uit
    await c._async_update_data()
    assert c.vacation_on is False and c.vacation_return is None
    # uurrapport
    assert timers and timers[0][1] == {"minute": 0, "second": 15}
    await timers[0][0]()
    rep = [x for x in notes if x[0] == "dewarmte_uurrapport"][-1]
    assert "aanvoersetpoint" in rep[2] and Hass.services.calls[-1][1] == "mobile_app_test", Hass.services.calls
    c.data = data; cops = [sens.DWSensorEntity(c, Entry(), d_) for d_ in sens.COP_SENSORS]
    assert len(cops) == 12 and cops[0]._attr_unique_id == "abc_cop_ao_week"
    for e_ in cops:
        e_.native_value; e_.extra_state_attributes                       # mag niet crashen
    assert c.cop.last.get("ao") is not None or c._last_values.get("ao_pm_energy") is None
    raw_s = [r for r in regs.RAW if r.bit is None or isinstance(r.bit, str)]; raw_b = [r for r in regs.RAW if isinstance(r.bit, int)]
    vals = data["v"]["raw"]
    assert vals["r1_80"] == 23 and vals["r1_0_12"] is True and vals["r2_53"] == 45
    print("PASS ha-glue:", n + len(sens.EXTRA), "hoofd-sensors +", len(raw_s), "register-sensors,", len(binm.BINARIES), "+", len(raw_b),
          "binaire sensors |", len(published), "frames, writes:", writes)
    print("     uurrapport:", rep[1]); print("     " + rep[2].replace("\n", "\n     "))

    # ---- servicemodus
    try:
        await c.async_service_write(1, 390, 15, "flow low"); assert False, "zonder servicemodus mag niets"
    except HAErr: pass
    c.set_service_mode(True); assert c.service_mode
    await c.async_service_write(1, 390, 15, "flow low")
    await c.async_service_write(1, 269, -30, "lagedruk")                # negatief -> two's complement
    assert (1, 390, 15) in writes and (1, 269, 0x10000 - 30) in writes
    try:
        await c.async_service_write(1, 390, 500, "flow low"); assert False, "buiten tabelgrenzen"
    except HAErr: pass
    try:
        await c.async_service_write(1, 816, 8, "force defrost"); assert False, "commandobits nooit"
    except HAErr: pass
    data = await c._async_update_data()
    assert data["v"]["raw"]["r1_269"] == -30 and data["v"]["raw"]["r1_390"] == 15
    assert os.path.exists("/tmp/dw_obs_test/servicelog.csv")
    c.service_until = time.monotonic() - 1; await c._async_update_data(); assert not c.service_mode

    # ---- watersysteem ontluchten: alleen 816 bit 4, lezen-aanpassen-schrijven
    SUN[816] = 0x0400                                       # bit 10 'allow backwater' staat aan
    try:
        await c.async_start_vent(); assert False, "zonder servicemodus mag niets"
    except HAErr: pass
    c.set_service_mode(True)
    n769 = sum(1 for w_ in writes if w_[:2] == (1, 769))
    await c.async_start_vent()
    assert writes[-1] == (1, 816, 0x0410) and c.vent, writes[-1]
    SUN[769] = 45                                           # regeling zou 769 willen corrigeren...
    await c._async_update_data(); assert c.vent["seen"]
    assert sum(1 for w_ in writes if w_[:2] == (1, 769)) == n769   # ...maar laat pomp AO met rust
    SUN[816] = 0x0400                                       # SunRain is klaar en zet de bit zelf terug
    await c._async_update_data(); assert c.vent is None and "klaar" in notes[-1][1], notes[-1]
    SUN[816] = 0x0400; await c.async_start_vent(); c.vent["start"] -= 31 * 60
    await c._async_update_data(); assert c.vent is None and writes[-1] == (1, 816, 0x0400)
    SUN[769] = 28; c.service_until = time.monotonic() - 1

    # ---- desinfectie (alleen warmtepomp)
    PT[10], PT[11] = 62, 20
    for st in c._sched.values(): st["next"] = 0.0          # instellingen direct opnieuw lezen
    await c._async_update_data()
    await c.async_start_disinfection()
    assert writes[-1] == (2, 6, 62) and c.disinfect["phase"] == "opwarmen", (writes[-3:], c.disinfect, c.actions[-1], c._last_values["raw"].get("r2_10"))
    PT[53] = 61; await c._async_update_data()
    assert c.disinfect["phase"] == "vasthouden" and "nog" in c.disinfect_text()
    c.disinfect["reached"] -= 21 * 60; await c._async_update_data()
    assert c.disinfect is None and writes[-1][:2] == (2, 6) and writes[-1][2] != 62
    assert any(n[0] == "dewarmte_desinfectie" and "geslaagd" in n[1] for n in notes)

    # ---- automatische desinfectie wacht op een stookbeurt (hooguit een dag)
    c.engine.last_hot = time.time() - 7.2 * 86400; PT[53] = 50; f0 = SUN[64]; SUN[64] = 0
    for _ in range(2):
        for st in c._sched.values(): st["next"] = 0.0
        c._last_plan = 0; await c._async_update_data()
    assert c.disinfect is None and not c.engine.running
    SUN[64] = f0
    for st in c._sched.values(): st["next"] = 0.0
    # ---- automatische desinfectie: 8 dagen niet heet -> start vanzelf (ook zonder goedkoopste moment)
    c.engine.last_hot = time.time() - 8.2 * 86400; PT[53] = 50
    c._last_plan = 0; await c._async_update_data()
    assert c.disinfect is not None and "automatisch" in c.actions[-1]["why"], c.actions[-1]
    await c.async_stop_disinfection()
    c._last_plan = 0; await c._async_update_data()
    assert c.disinfect is None                                                  # niet meteen opnieuw (max 1x per dag)

    # ---- meldingen, weekrapport, compressorstarts
    assert timers[1][1] == {"hour": 19, "minute": 0, "second": 30}
    c.alerts._since["modbus"] = time.monotonic() - 11 * 60
    st1 = c._sched[(1, 0, 15)]; ok_before = st1["ok"]; st1["ok"] = time.monotonic() - 3600
    ev = c.alerts.update(time.monotonic(), False, False, "", False, "", [])
    assert ev and "Geen verse data" in ev[0][1], ev
    st1["ok"] = ok_before
    await c.async_send_week_report(reset=False)
    wk = [x for x in notes if x[0] == "dewarmte_weekrapport"][-1]
    assert "tussenstand" in wk[1] and "Compressor:" in wk[2], wk
    assert c.last_week["titel"] and "kamers" in c.last_week
    print("     weekrapport:", wk[1]); print("     " + wk[2].replace("\n", "\n     "))

    # ---- oude MQTT-discovery opruimen (alleen dewarmte_* van de oude app)
    async def _clean():
        return await c.async_cleanup_old_discovery(wait=0.05)
    task = asyncio.ensure_future(_clean()); await asyncio.sleep(0.01)
    M = types.SimpleNamespace
    cb = subs["homeassistant/#"]
    cb(M(topic="homeassistant/sensor/dhw_2_22_16_x/config", retain=True,
         payload='{"unique_id": "dewarmte_dhw_2_22_16_x", "state_topic": "dewarmte/dhw_2/x/state", "availability_topic": "dewarmte/bridge/availability"}'))
    cb(M(topic="homeassistant/sensor/ander/config", retain=True, payload='{"unique_id": "iets_anders"}'))
    assert await task == 3
    assert sorted(t for t, p, r in retained if p == "" and r) == ["dewarmte/bridge/availability",
        "dewarmte/dhw_2/x/state", "homeassistant/sensor/dhw_2_22_16_x/config"], retained

    async def settle():
        if c._room_task: await c._room_task
    async def upd():
        r = await c._async_update_data(); await settle(); return r
    # ---- zelflerende kamerregeling (vervangt VTherm)
    h.states.d.update({
        "sensor.t_w": St("19.6"), "climate.trv_w": St("heat", temperature=20.5, current_temperature=21.0),
        "number.w_open": St("40"), "number.w_close": St("60"),
        "fan.jaga": St("off", percentage=0),
        "sensor.t_f": St("20.6"), "climate.trv_f": St("off", temperature=17.0),
        "number.f_open": St("100"), "number.f_close": St("0")})
    c.room_cfgs = rooms_m.parse_room_config(
        "climate.woonkamer | Woonkamer | sensor.t_w | climate.trv_w | number.w_open | number.w_close | 20,5 | 19 | fan.jaga\n"
        "climate.b | Finn | sensor.t_f | climate.trv_f | number.f_open | number.f_close | 19 | 18")
    c.rooms_ctl = rooms_m.RoomController(c.room_cfgs)
    c.planner.capped.add("climate.b")                                        # slaapkamer: maximum 20 °C
    ents = [clim.RoomThermostat(c, Entry(), x) for x in c.room_cfgs]
    assert ents[0]._attr_unique_id == "abc_room_woonkamer" and not ents[0].available
    h.states.d["climate.woonkamer"].attributes.pop("valve_open_percent", None)   # VTherm al uit
    c._last_room = 0; await upd()                           # uit: alleen meekijken
    assert not any(x[0] == "number" for x in Hass.services.calls)
    assert c.room_info["climate.woonkamer"]["valve"] == 40                   # klep uit opening/closing afgeleid
    MAPS[1][25] = 1 << 6                                                     # circulatiepomp AO draait
    await c.async_set_room_control(True)
    assert c.engine.offset == 0 and c.engine.trim == 0
    for st_ in c._sched.values(): st_["next"] = 0.0
    c._last_room = 0; await upd()
    calls = [x for x in Hass.services.calls if x[0] in ("number", "fan") or x[1] == "set_hvac_mode"]
    wo, wc = int(h.states.d["number.w_open"].state), int(h.states.d["number.w_close"].state)
    assert wo + wc == 100 and wo > 40, (wo, wc, c.room_info["climate.woonkamer"])   # 0,9 K te koud: verder open
    fo, fc = int(h.states.d["number.f_open"].state), int(h.states.d["number.f_close"].state)
    assert fo + fc == 100 and fo < 100, (fo, fc, c.room_info["climate.b"])
    assert ("climate", "set_hvac_mode", {"entity_id": "climate.trv_f", "hvac_mode": "heat"}) in Hass.services.calls
    assert c.rooms_ctl.state["climate.woonkamer"].fan_target == 0.30, c.room_info["climate.woonkamer"]
    await c._on_fan_tick()                                                   # fanhelling: 1 % per 12 s
    assert h.states.d["fan.jaga"].state == "on" and h.states.d["fan.jaga"].attributes["percentage"] == 1, calls
    await c._on_fan_tick()                                                   # te snel na de vorige stap: wacht
    assert h.states.d["fan.jaga"].attributes["percentage"] == 1
    assert ents[0].available and ents[0].native_current_temperature == 19.6 and ents[0].hvac_action == "heating"
    assert ents[0].extra_state_attributes["valve_open_percent"] == wo
    assert c._room("climate.woonkamer").valve == wo
    tgt = c.room_info["climate.woonkamer"]["target"]                       # TRV-setpoint ruim boven doel
    assert ("climate", "set_temperature", {"entity_id": "climate.trv_w", "temperature": min(25.0, round((tgt + 4) * 2) / 2)}) \
        in Hass.services.calls, [x for x in Hass.services.calls if x[1] == "set_temperature"]
    # verlaging per kamer: afwezig en duur per kamer instelbaar, ze stapelen niet
    xy = rooms_m.parse_room_config(
        "climate.x | X | s.x | c.x | n.xo | n.xc | 20 | 20 | afwezig=1 | duur=0,5\n"
        "climate.y | Y | s.y | c.y | n.yo | n.yc | 18,5 | 18,5 | duur=1 | afwezig=1")
    assert (xy[0].away, xy[0].price_down, xy[1].away, xy[1].price_down, xy[0].fan) == (1.0, 0.5, 1.0, 1.0, None)
    keep_active, keep_off = c._plan_active, c.planner.offset
    c._plan_active = lambda: True
    def tg(cfg, home): return c._room_target(cfg.key, cfg, time.time(), home, False)[0]
    keep_blk = c._block_ahead
    c._block_ahead = lambda now: None                                       # testprijzen: geen voorverwarmen
    c.planner.offset = -1.0                                                 # duur
    assert (tg(xy[0], True), tg(xy[1], True)) == (19.5, 17.5)              # duur: -0,5 resp. -1
    assert (tg(xy[0], False), tg(xy[1], False)) == (19.0, 17.5)            # afwezig én duur: grootste telt
    c.planner.offset = 0.0
    assert (tg(xy[0], False), tg(xy[1], False), tg(xy[0], True)) == (19.0, 17.5, 20.0)
    c._plan_active, c.planner.offset = keep_active, keep_off
    c._block_ahead = keep_blk
    t_pb = time.time()
    c._block_ahead = lambda now: now + 3600                                 # over een uur dure stroom
    tp, why_p = c._room_target(xy[0].key, xy[0], t_pb, True, False)
    c._block_ahead = lambda now: None
    tn, _ = c._room_target(xy[0].key, xy[0], t_pb, True, False)
    assert tp == tn + 1 and "dure stroom" in why_p, (tp, tn, why_p)
    c._block_ahead = keep_blk
    c.settings.price_block = 0.0                                           # rest van de test: testprijzen niet blokkeren
    c.engine.s.price_block = 0.0
    c._room_offset.clear()
    # handmatig: doel tot het volgende blok, max. 3 uur
    await ents[1].async_set_temperature(temperature=21.0); await settle()
    assert ents[1].preset_mode == "handmatig" and ents[1].native_target_temperature == 20.0   # slaapkamer-maximum 20
    await ents[1].async_set_preset_mode("schema"); await settle(); assert ents[1].preset_mode == "schema"
    await ents[1].async_set_hvac_mode("off"); await settle()
    assert h.states.d["number.f_open"].state == "0" and ents[1].hvac_action == "off"
    # TRV die niet antwoordt: fout gelogd, regeling loopt door
    Hass.dead.add("number.w_open"); h.states.d["sensor.t_w"].state = "22.8"
    c._last_room = 0; await upd()
    assert c.rooms_ctl.state["climate.woonkamer"].trv_ok is False
    assert any(a_["name"] == "klep Woonkamer" and not a_["ok"] for a_ in c.actions)
    Hass.dead.clear()
    # kamersensor die al 2 uur niets meldt: terugval op de TRV-sensor
    from datetime import timedelta
    h.states.d["sensor.t_w"].last_updated = datetime.now(timezone.utc) - timedelta(hours=2)
    c._last_room = 0; await upd()
    i_w = c.room_info["climate.woonkamer"]
    assert i_w["sensor_stale"] is True and i_w["current"] == 21.0, i_w
    # pomp draait (warmtevraag): kamers laden mee tot doel + 0,5, slaapkamer niet boven het maximum
    c.engine.demand = True
    c._last_room = 0; await upd()
    assert c.room_info["climate.woonkamer"]["charge_target"] == c.room_info["climate.woonkamer"]["target"] + 0.5
    assert c.room_info["climate.b"]["charge_target"] <= max(20.0, c.room_info["climate.b"]["target"] or 0)
    # koud water hield de klep dicht en de pomp staat stil: de kamer moet toch warmte vragen (geen impasse)
    kw = "climate.woonkamer"; rsw = c.rooms_ctl.state[kw]
    keep_t = h.states.d["sensor.t_w"].state; keep_lu = h.states.d["sensor.t_w"].last_updated
    h.states.d["sensor.t_w"].state = "20.0"; h.states.d["sensor.t_w"].last_updated = datetime.now(timezone.utc)
    rsw.tr_f, rsw.rate = 20.0, 0.0; rsw.hist.clear(); rsw.window_until = 0.0
    rsw.cold, rsw.cold_ts = True, 13.0
    keep_step = c._room_step
    async def cold_step(v): return await keep_step({**(v or {}), "circulation_ao": False})
    c._room_step = cold_step                                              # warmtepomp uit, geen doorstroming
    rsw.window_until = 0.0
    c._last_room = 0; await upd()
    c._room_step = keep_step
    assert rsw.cold, "koud-vlag onverwacht gewist"
    if True:
        assert c._room_inputs[kw].valve >= c.engine.s.room_valve_on, (c._room_inputs[kw], rsw.u_demand, rsw.reason, rsw.window_until, time.time())
        assert (rsw.u or 0) == 0.0, rsw.u
    rsw.cold = False
    h.states.d["sensor.t_w"].state = keep_t; h.states.d["sensor.t_w"].last_updated = keep_lu
    c._last_room = 0; await upd()
    # koud buiten (1,5 °C): ander dag/nachtdoel volgens koud=…@2
    import dataclasses
    cold_cfg = dataclasses.replace(c.room_cfgs[0], cold_day=19.5, cold_night=18.5, cold_below=2.0)
    t_cold, why_cold = c._room_target(cold_cfg.key, cold_cfg, time.time(), True, False)
    assert "koud buiten" in why_cold and ("comfort) 19.5" in why_cold or "eco) 18.5" in why_cold), (t_cold, why_cold)
    # vaste afwezig-temperaturen (afwezig=18/17,5)
    abs_cfg = dataclasses.replace(c.room_cfgs[0], away_day=18.0, away_night=17.5)
    t_abs, why_abs = c._room_target(abs_cfg.key, abs_cfg, time.time(), False, False)
    assert "afwezig 18" in why_abs or "afwezig 17.5" in why_abs, (t_abs, why_abs)
    # kinderen afwezig: alleen kamers met 'kind', alleen handmatig
    kid_cfg = dataclasses.replace(abs_cfg, kid=True)
    t_kid_home, _ = c._room_target(kid_cfg.key, kid_cfg, time.time(), True, False, probe=True)
    c.kids_away = True
    t_kid_away, why_kid = c._room_target(kid_cfg.key, kid_cfg, time.time(), True, False, probe=True)
    t_other, why_other = c._room_target(abs_cfg.key, abs_cfg, time.time(), True, False, probe=True)
    assert t_kid_away < t_kid_home and "kinderen afwezig" in why_kid, (t_kid_home, t_kid_away, why_kid)
    assert t_other == t_kid_home and "kinderen" not in why_other
    swm = load("switch"); ksw = swm.KidsAwaySwitch(c, Entry())
    assert ksw.is_on
    await ksw.async_turn_off(); assert not c.kids_away and not ksw.is_on
    # opnieuw leren (lek/raam open): huismodel terug naar beginwaarden, oude meetpunten van de kamer weg
    k0r = c.room_cfgs[0].key
    await c.async_relearn(k0r)
    assert c.v4.params[k0r].fitted_at is None
    assert all("T_" + k0r not in r for r in c.v4.samples.rows if r["t"] < time.time() - 5)
    assert isinstance(c.v4.leak_problems(), list)
    txtm = load("text"); mk = txtm.MarkText(c, Entry()); mk.async_write_ha_state = lambda: None
    await mk.async_set_value("buffervat geplaatst"); assert "buffervat" in mk.native_value
    # kalibratie (punt 8): handmeting zet een correctie op de kamertemperatuur
    k0 = c.room_cfgs[0].key
    c.calib.raw[k0] = []
    c.calib.apply(k0, time.time(), 19.5)
    raw0 = True
    if raw0:
        msg = await c.async_calibrate(k0, 20.0)
        assert "correctie" in msg and abs(c.calib.offset(k0) - 0.5) < 0.3, msg
        cn = num.CalibrationNumber(c, Entry(), c.room_cfgs[0]); cn.async_write_ha_state = lambda: None
        await cn.async_set_native_value(0)
        assert c.calib.offset(k0) == 0.0 and "gewist" in cn.extra_state_attributes["laatste_melding"]
    # bezetting (punt 5): bedsensor, overdag niet bezet -> afwezig-doel van die kamer
    occm = load("occupancy")
    c.occ = occm.Occupancy([occm.OccCfg(abs_cfg.key, "bed", ["binary_sensor.bed"])], lead_h=1.5)
    day0 = time.mktime(time.localtime()[:3] + (12, 0, 0, 0, 0, -1)) - 20 * 86400
    for d_ in range(14):
        c.occ.event(abs_cfg.key, day0 + d_ * 86400 + 10.5 * 3600, True)      # 22:30 in bed
        c.occ.event(abs_cfg.key, day0 + (d_ + 1) * 86400 - 5.25 * 3600, False)  # 06:45 op
    noon = time.mktime(time.localtime()[:3] + (14, 0, 0, 0, 0, -1))
    t_noon, why_noon = c._room_target(abs_cfg.key, abs_cfg, noon, True, False, probe=True)
    t_eve, why_eve = c._room_target(abs_cfg.key, abs_cfg, noon + 8 * 3600, True, False, probe=True)
    assert "niet bezet" in why_noon and "slaaptijd 22:30" in why_eve and t_noon <= t_eve, (t_noon, why_noon, t_eve, why_eve)
    c.occ = occm.Occupancy([])
    flo_cfg = dataclasses.replace(abs_cfg, floor=24.0)
    _tf = c._room_target(flo_cfg.key, flo_cfg, time.time(), False, False); assert _tf[0] == 24.0 and "minimum" in _tf[1], _tf
    # terugtijd: ver weg = extra lager, vlak voor terugkomst = thuisdoel (opwarmen)
    c.cfg["return_entity"] = "input_datetime.terug"
    base_cfg = c.room_cfgs[0]
    t_home, _ = c._room_target(base_cfg.key, base_cfg, time.time(), True, False)
    t_away, _ = c._room_target(base_cfg.key, base_cfg, time.time(), False, False)
    h.states.d["input_datetime.terug"] = St("2030-01-01 18:00:00", has_date=True, timestamp=time.time() + 6 * 3600)
    c._ret = c._return_info(time.time())
    t_long, why_long = c._room_target(base_cfg.key, base_cfg, time.time(), False, False)
    assert "terug om" in why_long and "opwarmen vanaf" in why_long and t_long <= t_away - 0.5 + 1e-9, \
        (t_long, t_away, why_long)
    h.states.d["input_datetime.terug"] = St("2030-01-01 18:00:00", has_date=True, timestamp=time.time() + 1800)
    c._ret = c._return_info(time.time()); c._lead_cache = None
    t_pre, why_pre = c._room_target(base_cfg.key, base_cfg, time.time(), False, False)
    assert "opwarmen voor thuiskomst" in why_pre and t_pre == t_home, (t_pre, t_home, why_pre)
    c.cfg.pop("return_entity")
    # V4 punt 6: geleerde thuiskomst als iedereen weg is
    arrm = load("arrival")
    h.states.d["person.p"] = St("not_home", latitude=52.20, longitude=6.41)
    c.cfg["presence_entity"] = "input_boolean.thuis"; h.states.d["input_boolean.thuis"] = St("off")
    c._persons = ["person.p"]
    c.arrivals = arrm.Arrivals()
    _lt = time.localtime()
    t_now = time.mktime((_lt.tm_year, _lt.tm_mon, _lt.tm_mday, 12, 0, 0, 0, 0, -1))   # vast: 12:00 vandaag
    for wk in range(4):
        base = t_now - (wk + 1) * 7 * 86400
        c.arrivals.event(base - 5 * 3600, False)
        c.arrivals.event(base + 1800, True)                    # elke week op deze weekdag: ±30 min na 'nu' thuis
    c.arrivals.event(t_now - 5 * 3600, False)
    c._person_update(t_now)
    ri = c._return_info(t_now)
    assert ri is not None, c.arrivals.export()
    if True:
        assert ri["bron"] == "geleerd" and ri["lead"] > 0, ri
        c._ret = ri
        _tg, why_g = c._room_target(base_cfg.key, base_cfg, t_now, False, False)
        assert "thuis" in why_g, why_g
    assert c.arrival_state() and "thuiskomsten_per_dag" in c.arrival_attrs()
    h.states.d["person.p"] = St("home")
    assert c._return_info(t_now) is None                       # iemand thuis: geen geleerde thuiskomst
    c._persons, c._ret = [], None
    del h.states.d["person.p"]; c.cfg.pop("presence_entity")
    # uitzetten: TRV's krijgen hun eigen regeling terug
    await c.async_set_room_control(False)
    assert h.states.d["number.w_open"].state == "100" and h.states.d["number.w_close"].state == "0"
    assert h.states.d["fan.jaga"].state == "off"
    last = [x for x in Hass.services.calls if x[1] == "set_temperature" and x[2]["entity_id"] == "climate.trv_w"][-1]
    assert last[2]["temperature"] == c.room_info["climate.woonkamer"]["target"], last   # teruggeven: kamerdoel
    print("PASS kamerregeling:", {k: (i["valve"], i["target"], i["valve_reason"][:40]) for k, i in c.room_info.items()})

    # ---- uurrapport: niet meer elk uur naar de telefoon, problemen gaan naar het dagoverzicht (V4 punt 11)
    n0 = sum(1 for x in Hass.services.calls if x[0] == "notify")
    await c.async_send_report()
    probs = c.last_report["problemen"]
    n1 = sum(1 for x in Hass.services.calls if x[0] == "notify")
    assert n1 == n0 and (bool(c.digest.items) or not probs), (probs, n0, n1)
    c.digest.last_sent = None
    await c.async_send_daily()
    n2 = sum(1 for x in Hass.services.calls if x[0] == "notify")
    assert n2 == n1 + 1 and not c.digest.items and c.digest.last_sent
    c.report.sample_rooms({"k": {"name": "Woonkamer", "current": 17.0, "target": 18.5}})
    c.report.actions.append({"ok": False, "name": "klep Finn", "new": "0 %", "error": "MAC_NO_ACK", "time": "x", "old": "?"})
    probs = c.report.problems({}, True, 5, ["Finn"], 45)
    assert any("Woonkamer" in x for x in probs) and any("Pendelen" in x for x in probs), probs
    assert any("MAC_NO_ACK" in x for x in probs) and any("TRV Finn" in x for x in probs), probs
    print("PASS uurrapport:", probs)


    # ---- V4 (meekijken): meetpunten, plan met weersverwachting, sensoren
    import math as _m
    v4m = load("v4"); hm = load("house")
    Hass.config.latitude, Hass.config.longitude = 52.16, 6.41
    h.states.d["weather.forecast_home"] = St("cloudy", cloud_coverage=60, wind_speed=12)
    _orig_call = Hass.services.async_call
    async def _call(domain, svc, data, blocking=False, return_response=False):
        if (domain, svc) == ("weather", "get_forecasts"):
            h0 = time.time() - time.time() % 3600
            return {data["entity_id"]: {"forecast": [
                {"datetime": datetime.fromtimestamp(h0 + i * 3600, timezone.utc).isoformat(),
                 "temperature": 3 + 3 * _m.sin(i / 4), "wind_speed": 15, "cloud_coverage": 50} for i in range(48)]}}
        return await _orig_call(domain, svc, data, blocking, return_response)
    Hass.services.async_call = staticmethod(_call)
    keys = [x.key for x in c.room_cfgs]
    rows, t0 = [], time.time() - 3 * 86400
    t0 -= t0 % 900
    T = {k: 19.0 for k in keys}
    for i in range(3 * 96):
        on = (i % 16) < 6
        r = {"t": t0 + i * 900, "to": 3.0, "sun": 0.0, "wind": 10.0, "q": 3.0 if on else 0.0, "p": 800 if on else 20,
             "f": 40 if on else 0, "defrost": 0.0, "dhw": 0.0, "silent": 1.0}
        if on:
            r["ts"] = 32.0
        for k in keys:
            T[k] += (0.06 * (32 - T[k]) if on else 0) * 0.25 - 0.05 * (T[k] - 3) * 0.25
            r["T_" + k], r["u_" + k] = round(T[k], 2), 1.0 if on else 0.0
        rows.append(r)
    c.v4.samples = hm.Samples(rows)
    c.v4._backfilled = True
    c.v4.params = {k: hm.fit_room(rows, k, keys, hm.RoomParams(), rows[-1]["t"]) for k in keys}
    c.v4._last_fit_day = time.strftime("%Y-%m-%d")
    for k in keys:
        c.room_info.setdefault(k, {})["current"] = 19.0
    await c.v4._async_plan()
    assert c.v4.plan is not None, c.v4.status
    pa = c.v4.plan_attrs()
    assert pa["stuurt"] is False and len(pa["uren"]) >= 12 and "kWh" in pa["uitleg"], pa
    assert c.v4.plan_state() in ("uit",) or c.v4.plan_state().endswith("°C")
    for desc in sens.V4_SENSORS:
        val = desc.value_fn({**data, "c": c}); desc.attrs_fn({**data, "c": c})
        assert val is None or isinstance(val, (int, float, str)), (desc.key, val)
    assert c.v4.room_forecast(keys[0]) is not None
    ok, why = c.v4.reliable()
    assert ok is False and "0 van 7" in why, why
    c.v4.feed(v, d)                                     # meetpunt verzamelen mag niet falen
    print("PASS V4 meekijken:", c.v4.plan_state(), "|", pa["uitleg"][:90])

    # ---- V4 punt 2: sturen met vangnet
    assert c.v4.steer_now() is None and c.v4.steer_check()[1] == "schakelaar uit"
    await c.v4.async_set_steer(True)
    assert c.v4.steer_now() is None and "niet betrouwbaar" in c.v4.steer_check()[1]
    good = {"model": 0.3, "blijft_gelijk": 0.6}
    c.v4.scores = [{"datum": f"2026-11-{20 + i}", "1u": good, "4u": good, "12u": good} for i in range(7)]
    for k in keys:                                      # kamers precies zoals het plan verwacht
        c.room_info[k]["current"] = c.v4._expected(k, time.time())
        c.room_info[k]["target"] = c.v4.plan["pi"].targets[0].get(k)
    st = c.v4.steer_now()
    assert st is not None and set(st) == {"on", "supply", "charge"}, c.v4.steer_check()
    inp_ = c._inputs(v, s)
    assert inp_.plan_on == st["on"] and inp_.plan_offset is None   # prijsplanner staat opzij als V4 stuurt
    c.room_info[keys[0]]["current"] -= 0.5              # kouder dan voorspeld -> vangnet
    ok, why = c.v4.steer_check()
    assert not ok and why.startswith("vangnet"), why
    assert c.v4.steer_now() is None and c.v4.fallback_until > time.time()
    assert c.v4.plan_attrs()["stuurt"] is False
    await c.v4.async_set_steer(False)
    print("PASS V4 sturen + vangnet:", why)

    # ---- V4 punt 3: doel kiezen (kWh / euro / euro met kWh als scheidsrechter)
    selm = load("select")
    sel = selm.ObjectiveSelect(c, Entry())
    assert sel.current_option == selm.LABELS["eur_kwh"]
    await sel.async_select_option(selm.LABELS["kwh"])
    assert c.v4.objective == "kwh" and c.v4._last_plan == 0.0
    await c.v4._async_plan()
    pa = c.v4.plan_attrs()
    assert pa["doel"] == "zo min mogelijk kWh" and "eur_plan" in pa and all("prijs" in x for x in pa["uren"])
    await sel.async_select_option(selm.LABELS["eur_kwh"])
    print("PASS V4 doel:", pa["doel"], "| € plan", pa["eur_plan"], "| CO2", pa["co2_kg_plan"])

    # ---- dashboard: elke verwijzing moet naar een echte entiteit wijzen
    ids = {("sensor", d.key) for d in sens.SENSORS + sens.EXTRA + sens.COP_SENSORS + sens.V4_SENSORS} | {("binary_sensor", d.key) for d in binm.BINARIES}
    ids |= {("sensor", x.key) for x in regs.RAW if not isinstance(x.bit, int)} | {("binary_sensor", x.key) for x in regs.RAW if isinstance(x.bit, int)}
    ids |= {("switch", "control"), ("switch", "service_mode"), ("switch", "plan"), ("switch", "vacation"), ("switch", "room_control"), ("switch", "v4_steer"), ("select", "v4_objective"), ("text", "v4_mark"), ("switch", "kids_away"), ("datetime", "vacation_return"), ("button", "report_now"), ("button", "disinfect_start"), ("button", "disinfect_stop"), ("button", "week_now"), ("button", "month_now"), ("button", "relearn_woonkamer"), ("button", "vent_start"), ("button", "vent_stop")}
    ids |= {("number", f"n{k[0]}_{k[1]}") for k in load("writes").SERVICE}
    bad = []
    def resolve(platform, key):
        if (platform, key) not in ids: bad.append((platform, key))
        return f"{platform}.dw_{key}"
    board = dash.build(resolve, ["climate.kamer_1", "climate.kamer_2"])
    assert not bad, bad
    text = yaml.safe_dump(board, allow_unicode=True, sort_keys=False)
    assert yaml.safe_load(text) == board
    numbers = sum(len(cd["entities"]) for cd in board["views"][6]["cards"] if cd.get("type") == "entities")
    assert numbers == len(load("writes").SERVICE), (numbers, len(load("writes").SERVICE))
    open("/tmp/dw_dashboard.yaml", "w").write(text)
    print("PASS service/desinfectie/dashboard:", len(board["views"]), "views,", numbers, "service-instellingen,",
          len(text.splitlines()), "regels YAML")
    print("     bus:", {k: x["ok"] for k, x in s.items()}, "| voorgenomen:", d["summary"], "| blokkades:", d["blocks"])
    print("     obs-log:", os.listdir("/tmp/dw_obs_test"))
asyncio.run(main())
