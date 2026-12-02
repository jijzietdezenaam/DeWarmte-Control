"""Tests voor V4 punt 6: thuiskomst leren, afstand en opwarmtijd."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import arrival as A  # noqa: E402
import house as H  # noqa: E402


def at(day: int, hh: int, mm: int = 0) -> float:
    """Lokale tijd: 2026-11-02 (maandag) + day dagen."""
    return time.mktime((2026, 11, 2 + day, hh, mm, 0, 0, 0, -1))


def learned():
    a = A.Arrivals()
    for wk in range(3):
        for d in range(5):
            day = wk * 7 + d
            a.event(at(day, 7, 30), False)
            a.event(at(day, 17, 20 + 10 * (wk % 2)), True)       # 17:20 of 17:30
        a.event(at(wk * 7 + 5, 10), False)                          # zaterdag kort weg: telt niet (< 2 u)
        a.event(at(wk * 7 + 5, 11), True)
    return a


def test_learns_weekday_return_and_ignores_short_trips():
    a = learned()
    assert len(a.rec) == 15
    a.event(at(21, 7, 30), False)                                   # maandag weer weg
    exp = a.expected(at(21, 12))
    assert exp is not None and abs(exp - at(21, 17, 20)) < 11 * 60
    assert a.expected(at(21, 20)) is None                           # later dan ooit: geen verwachting
    s = a.summary()
    assert s["ma"]["overdag_weg"] and s["za"] is None
    b = A.Arrivals(a.export())
    assert b.rec == a.rec and b.away_since == a.away_since


def test_not_away_means_no_expectation():
    a = learned()
    assert a.expected(at(21, 12)) is None


def test_approach_heading_home_and_eta():
    ap = A.Approach()
    t = at(0, 16, 0)
    ap.update("p", t, 40.0)
    ap.update("p", t + 600, 32.0)                                   # 8 km in 10 min = 48 km/u
    d, head, v = ap.state("p", t + 600)
    assert head and 40 < v < 60
    r = A.effective_return(t + 600, at(0, 17, 30), [(d, head, v)])
    assert r and r[0] < at(0, 17, 30) and "onderweg" in r[1]


def test_late_when_still_far_and_not_moving():
    ap = A.Approach()
    t = at(0, 17, 0)
    ap.update("p", t - 900, 60.0)
    ap.update("p", t, 60.0)                                         # nog op het werk, 60 km
    r = A.effective_return(t, at(0, 17, 30), [ap.state("p", t)])
    assert r and r[0] > at(0, 18, 0) and "later" in r[1]
    r2 = A.effective_return(t, at(0, 17, 30), [(None, False, None)])   # geen GPS: geleerde tijd
    assert r2 and abs(r2[0] - at(0, 17, 30)) < 1
    assert A.effective_return(t, None, [(60.0, False, None)]) is None


def test_distance():
    assert 55 < A.distance_km(52.16, 6.41, 52.09, 5.12) < 95


def test_preheat_hours_from_model():
    p = {"a": H.RoomParams([0.12, 0.03, 0.10, 0.0, 0.0, 0.10, 10.0], 0.1, 1.0, 100),
         "b": H.RoomParams([0.005, 0.03, 0.10, 0.0, 0.0, 0.10, 10.0], 0.1, 1.0, 100)}   # b: te zwak, telt niet
    temps = {"a": 17.5, "b": 17.5}
    cold = H.preheat_hours(p, temps, dict(temps), {"a": 20.0, "b": 20.0}, to=0.0, ts=36.0)
    mild = H.preheat_hours(p, temps, dict(temps), {"a": 20.0, "b": 20.0}, to=10.0, ts=31.0)
    assert cold is not None and 0.2 < cold < 6
    assert H.preheat_hours(p, {"a": 20.0, "b": 20.0}, {}, {"a": 20.0, "b": None}, 0.0, 36.0) == 0.0
    assert H.preheat_hours({}, temps, {}, {"a": 20.0}, 0.0, 36.0) is None
    assert mild is not None


def test_evening_outing_does_not_shift_work_return():
    a = learned()
    for wk in range(3):                                            # ook 's avonds een keer weg op maandag
        a.event(at(wk * 7, 19, 0), False)
        a.event(at(wk * 7, 22, 30), True)
    a.event(at(21, 7, 30), False)
    exp = a.expected(at(21, 12))
    assert abs(exp - at(21, 17, 25)) < 15 * 60                     # werk, niet het avondje uit
    a.event(at(21, 17, 30), True)
    a.event(at(21, 19, 0), False)
    exp2 = a.expected(at(21, 19, 10))
    assert abs(exp2 - at(21, 22, 30)) < 5 * 60                     # avond weg: avondtijd


def test_explicit_away_blocks_learned_return_until_home():
    a = learned()
    a.event(at(21, 7, 30), False)
    a.set_explicit_away()
    assert a.expected(at(21, 12)) is None
    assert A.effective_return(at(21, 12), a.expected(at(21, 12)), [(None, False, None)]) is None
    a.event(at(21, 17, 30), True)                   # thuis: vervalt
    a.event(at(22, 7, 30), False)
    assert a.expected(at(22, 12)) is not None and not a.explicit_away


def test_explicit_away_pressed_before_leaving_survives():
    a = learned()
    a.set_explicit_away()                           # op 'Weg' gedrukt, nog thuis
    a.event(at(21, 7, 29), True)
    a.event(at(21, 7, 30), False)
    assert a.explicit_away and a.expected(at(21, 12)) is None
