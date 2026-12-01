"""Tests voor V4 punt 5: bezetting uit bedsensoren en camera's."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import occupancy as O  # noqa: E402


def at(day: int, hh: int, mm: int = 0) -> float:
    """Lokale tijd: 2026-11-02 (maandag) + day dagen."""
    return time.mktime((2026, 11, 2 + day, hh, mm, 0, 0, 0, -1))


def test_parse_tokens():
    cfgs = O.parse("climate.g | Groot | s | t | o | c | 18,5 | 18,5 | bezet=bed:binary_sensor.a,binary_sensor.b\n"
                   "climate.k | Klein | s | t | o | c | 18,5 | 18,5 | kind | bezet=camera:binary_sensor.cam\n"
                   "climate.x | X | s | t | o | c | 18 | 18 | bezet=onzin:binary_sensor.z")
    assert [(c.key, c.kind, c.entities) for c in cfgs] == [
        ("climate.g", "bed", ["binary_sensor.a", "binary_sensor.b"]), ("climate.k", "camera", ["binary_sensor.cam"])]


def test_bed_learns_bedtime_and_wakeup():
    occ = O.Occupancy([O.OccCfg("g", "bed", ["b"])], lead_h=1.5)
    for d in range(10):
        occ.event("g", at(d, 22, 30), True)
        occ.event("g", at(d + 1, 3, 0), False)            # even eruit 's nachts
        occ.event("g", at(d + 1, 3, 5), True)
        occ.event("g", at(d + 1, 6, 45), False)
    wd = occ.window("g", weekend=False)
    assert wd and abs(wd[0] - 22.5) < 0.01 and abs(wd[1] - 6.75) < 0.01
    occ.set_now("g", False, at(11, 14))
    assert occ.occupied("g", at(11, 14))[0] is False                 # middag: niet bezet
    assert occ.occupied("g", at(11, 21, 15))[0] is True              # 1,5 u voor bedtijd: opwarmen
    assert occ.occupied("g", at(12, 5, 0))[0] is True                # nacht
    occ.set_now("g", True, at(11, 14))
    assert occ.occupied("g", at(11, 14))[0] is True                  # middagdutje: bed bezet


def test_camera_sleep_window_and_hold():
    occ = O.Occupancy([O.OccCfg("k", "camera", ["c"])], lead_h=1.0)
    for d in range(8):
        occ.event("k", at(d, 18, 10), True)
        occ.event("k", at(d, 19, 20), True)                 # laatste detectie: naar bed
        occ.event("k", at(d + 1, 7, 5), True)               # eerste detectie: wakker
        occ.event("k", at(d + 1, 7, 40), True)
    bed, up = occ.window("k", weekend=False)
    assert abs(bed - (19 + 20 / 60)) < 0.01 and abs(up - (7 + 5 / 60)) < 0.01
    occ.on_now["k"] = False
    occ.last_on["k"] = at(9, 11, 0)
    assert occ.occupied("k", at(9, 11, 20))[0] is True                # net nog gezien (30 min)
    assert occ.occupied("k", at(9, 12, 0))[0] is False                # overdag leeg
    assert occ.occupied("k", at(9, 12, 0), live=False)[0] is False
    assert occ.occupied("k", at(9, 23, 0), live=False)[0] is True     # slaaptijd


def test_not_enough_nights_counts_as_occupied():
    occ = O.Occupancy([O.OccCfg("g", "bed", ["b"])])
    occ.event("g", at(0, 22), True)
    occ.event("g", at(1, 7), False)
    ok, why = occ.occupied("g", at(1, 14))
    assert ok and "leren" in why
    st = O.Occupancy([O.OccCfg("g", "bed", ["b"])], occ.export())
    assert st.nights == occ.nights


def test_fixed_sleep_times_with_nap_and_camera():
    cfgs = O.parse("climate.k | Klein | s | t | o | c | 18,5 | 18,5 | kind | bezet=camera:binary_sensor.cam"
                   " | slaap=20:00-07:00,13:00-15:00\n"
                   "climate.f | Finn | s | t | o | c | 18,5 | 18,5 | slaap=20:00-07:00 | slaap_weekend=20:30-08:00")
    k, f = cfgs
    assert k.kind == "camera" and k.fixed == [(20.0, 7.0), (13.0, 15.0)]
    assert f.kind == "vast" and f.entities == [] and f.fixed_we == [(20.5, 8.0)]
    occ = O.Occupancy(cfgs, lead_h=1.5)
    occ.set_now("climate.k", False, at(0, 0))
    occ.last_on["climate.k"] = 0
    assert occ.occupied("climate.k", at(1, 6, 30))[0] is True        # nacht
    assert occ.occupied("climate.k", at(1, 8, 0))[0] is False        # ochtend: leeg
    assert occ.occupied("climate.k", at(1, 12, 15))[0] is False      # vóór dutje-opwarmen
    assert occ.occupied("climate.k", at(1, 12, 40))[0] is True       # 30 min vooraf
    assert occ.occupied("climate.k", at(1, 16, 0))[0] is False
    ok, why = occ.occupied("climate.k", at(1, 18, 45))
    assert ok and "20:00" in why                                       # 1,5 u voor bedtijd
    occ.set_now("climate.k", True, at(1, 10))
    assert occ.occupied("climate.k", at(1, 10))[0] is True            # camera ziet iemand
    # Finn: weekend later op; zaterdagochtend hoort bij vrijdagavond (werkdagtijden), zondagochtend bij zaterdag
    assert occ.occupied("climate.f", at(5, 7, 30))[0] is False        # za 07:30 (vrijdagnacht tot 07:00)
    assert occ.occupied("climate.f", at(6, 7, 30))[0] is True         # zo 07:30 (zaterdagnacht tot 08:00)
    assert occ.occupied("climate.f", at(5, 18, 45))[0] is False       # za: opwarmen pas vanaf 19:00
    assert occ.occupied("climate.f", at(5, 19, 5), live=False)[0] is True
    assert "vaste_slaaptijden" in occ.summary()["climate.f"]
