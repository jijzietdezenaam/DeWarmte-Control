"""Tests voor het V4-huismodel (puur Python)."""
import math
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import house as H  # noqa: E402

ROOMS = ["a", "b"]
TRUE = {"a": [0.12, 0.03, 0.10, 0.5, 0.05, 0.15, 10.0], "b": [0.08, 0.02, 0.15, 0.0, 0.0, 0.10, 20.0]}


def synth(days=8, seed=1):
    """Synthetisch huis met bekende parameters en een simpele thermostaat."""
    random.seed(seed)
    T = {"a": 19.0, "b": 18.0}
    tm = dict(T)
    rows = []
    t0 = 1_700_000_000 - 1_700_000_000 % H.SLOT_S
    on = False
    for i in range(int(days * 96)):
        t = t0 + i * H.SLOT_S
        hour = (i % 96) / 4
        to = 3 + 4 * math.sin((hour - 9) / 24 * 2 * math.pi)
        sun = max(0.0, math.sin((hour - 7) / 10 * math.pi)) * 0.4 if 7 < hour < 17 else 0.0
        if min(T.values()) < 18.6:
            on = True
        elif min(T.values()) > 19.4:
            on = False
        ts = 32 - 0.5 * to if on else None
        row = {"t": t, "to": round(to, 2), "sun": round(sun, 3), "wind": 10.0}
        if ts is not None:
            row["ts"] = ts
        q = 0.0
        for k in ROOMS:
            u = 1.0 if on and T[k] < 19.5 else 0.0
            row["T_" + k] = round(T[k] + random.gauss(0, 0.03), 2)
            row["u_" + k] = u
            q += 0.1 * u * max(0, (ts or T[k]) - T[k])
        row.update({"q": q, "p": q / 3.5 * 1000, "f": 40.0 if on else 0.0, "defrost": 0.0, "dhw": 0.0, "silent": 1.0})
        rows.append(row)
        for _ in range(3):                                   # 5-min substappen
            mean = sum(T.values()) / 2
            new = {}
            for k in ROOMS:
                th = mean * 2 - T[k]
                rate = H.room_rate(TRUE[k], T[k], tm[k], row["u_" + k], ts, to, th, sun)
                T2 = T[k] + rate / 12
                new[k] = (T2, tm[k] + (1 - math.exp(-1 / 12 / TRUE[k][6])) * (T2 - tm[k]))
            for k in ROOMS:
                T[k], tm[k] = new[k]
    return rows


def test_accumulator_averages_per_quarter():
    acc = H.Accumulator()
    t = 900 * 1000
    assert acc.add(t, {"x": 1.0}) is None
    assert acc.add(t + 10, {"x": 3.0, "y": None}) is None
    done = acc.add(t + 900, {"x": 5.0})
    assert done == {"t": t, "x": 2.0}


def test_samples_keep_14_days_and_merge():
    s = H.Samples()
    for i in range(20 * 96):
        s.add({"t": i * 900})
    assert s.days() <= 14.01
    added = s.merge([{"t": s.rows[0]["t"] - 900}, {"t": s.rows[5]["t"]}])
    assert added == 1


def test_fit_beats_persistence_on_synthetic_house():
    rows = synth()
    params = {}
    end = rows[-1]["t"] - 86400
    for k in ROOMS:
        params[k] = H.fit_room(rows, k, ROOMS, H.RoomParams(), end)
        assert params[k].fitted_at == end
    sc = H.score_window(params, rows, ROOMS, end - 12 * 3600, rows[-1]["t"] - 12 * 3600)
    assert sc["4u"]["model"] < sc["4u"]["blijft_gelijk"]
    assert sc["4u"]["model"] < 0.3


def test_fit_needs_a_day_of_data():
    rows = synth(days=0.5)
    p = H.fit_room(rows, "a", ROOMS, H.RoomParams(), rows[-1]["t"])
    assert p.fitted_at is None


def test_emitters_nonnegative_and_recover_scale():
    rows = synth()
    em = H.fit_emitters(rows, ROOMS)
    assert all(v >= 0 for v in em.values())
    assert 0.05 < em["a"] < 0.15 and 0.05 < em["b"] < 0.15


def test_cop_map_learns_slope():
    cop = H.CopMap()
    t = 0
    for hour in range(200):
        to = -4 + (hour % 9)
        ts = 26 + (hour % 7) * 2
        true = math.exp(math.log(3.5) - 0.03 * (ts - 30) + 0.04 * to)
        for qtr in range(4):
            q = 3.0
            cop.add_slot({"t": t, "to": to, "ts": ts, "q": q, "p": q / true * 1000, "f": 40, "dhw": 0, "silent": 0})
            t += 900
    cop.refit()
    assert abs(cop.coef[1] + 0.03) < 0.01
    assert abs(cop.coef[2] - 0.04) < 0.01
    assert cop.cop(0, 30, False) > cop.cop(0, 36, False)


def test_forecast_tracker_learns_bias():
    fc = H.ForecastTracker()
    t = 3600 * 1000
    for h in range(200):
        now = t + h * 3600
        fc.record(now, [{"t": now + lead * 3600, "to": 5.0} for lead in range(1, 25)])
        fc.observe(now, 4.0)                    # eigen sensor meet steeds 1 K kouder
    assert fc.bias["0-6"] < -0.8
    assert abs(fc.corrected(5.0, 2) - 4.0) < 0.2


def _plan_input(rows, params, em):
    i0 = len(rows) - 96
    hours = [{"t": rows[i0 + 4 * h]["t"], "to": rows[i0 + 4 * h]["to"], "sun": rows[i0 + 4 * h]["sun"]} for h in range(24)]
    temps = {k: rows[i0]["T_" + k] for k in ROOMS}
    tms = {k: H._tm_estimate(params[k].p, rows, i0, k) for k in ROOMS}
    return H.PlanInput(now=rows[i0]["t"], rooms=ROOMS, names={k: k for k in ROOMS}, temps=temps, tms=tms,
                       params=params, emitters=em, targets=[{"a": 19.0, "b": 19.0}] * 24, hours=hours,
                       curve=[round(32 - 0.5 * h["to"]) for h in hours])


def test_plan_keeps_comfort_and_not_worse_than_current_rule():
    rows = synth()
    params = {k: H.RoomParams(TRUE[k], 0.1, 1.0, 100) for k in ROOMS}
    em = {"a": 0.1, "b": 0.1}
    pi = _plan_input(rows, params, em)
    res = H.make_plan(pi, H.CopMap())
    assert res["plan"].viol <= res["base"].viol + 1e-6
    assert res["plan"].kwh_el <= res["base"].kwh_el + 1e-6
    for k in ROOMS:
        assert res["plan"].worst[k] <= H.DEFICIT_MAX + 0.05
    txt = H.explain(pi, res, H.CopMap())
    assert "kWh" in txt


def test_plan_prefers_lower_supply_when_cop_matters():
    rows = synth()
    params = {k: H.RoomParams(TRUE[k], 0.1, 1.0, 100) for k in ROOMS}
    pi = _plan_input(rows, params, {"a": 0.1, "b": 0.1})
    res = H.make_plan(pi, H.CopMap())
    used = [s for s, q in zip(res["supply"], res["plan"].heat_h) if s is not None and q > 0]
    assert used and sum(used) / len(used) <= sum(pi.curve) / len(pi.curve) + 0.5


def test_sun_index_day_and_night():
    noon = 1_796_216_400 - 1_796_216_400 % 86400 + 11 * 3600      # ~12:00 lokaal in december
    assert H.sun_index(noon, 52.16, 6.41, 0) > 0.1
    assert H.sun_index(noon, 52.16, 6.41, 100) < H.sun_index(noon, 52.16, 6.41, 0)
    assert H.sun_index(noon + 12 * 3600, 52.16, 6.41, 0) == 0.0


def test_plan_shifts_heat_to_warm_hours_and_buffers():
    """Koude nacht, warme middag: het plan buffert in de warme uren en verbruikt minder dan de huidige regel."""
    rows = synth()
    params = {k: H.RoomParams(TRUE[k], 0.1, 1.0, 100) for k in ROOMS}
    i0 = len(rows) - 96
    t0 = rows[i0]["t"]
    hours = []
    for h in range(24):
        to = -2 + 12 * max(0.0, math.sin((h - 2) / 12 * math.pi))       # 's middags ~10 °C, 's nachts −2
        hours.append({"t": t0 + h * 3600, "to": to, "sun": 0.0})
    temps = {k: 19.3 for k in ROOMS}
    pi = H.PlanInput(now=t0, rooms=ROOMS, names={k: k for k in ROOMS}, temps=temps, tms=dict(temps), params=params,
                     emitters={"a": 0.1, "b": 0.1}, targets=[{"a": 19.0, "b": 19.0}] * 24, hours=hours,
                     curve=[round(34 - 0.5 * h["to"]) for h in hours], caps={"b": 19.5})
    res = H.make_plan(pi, H.CopMap())
    assert res["plan"].viol == 0 and res["plan"].kwh_el < res["base"].kwh_el
    assert any(c > H.CHARGE_K for c in res["charge"])                  # er wordt gebufferd
    assert max(res["plan"].temps["b"]) <= 19.5 + 0.15                 # maximum van een kamer gerespecteerd
    assert "buffert" in H.explain(pi, res, H.CopMap())


def test_replay_day_measures_energy():
    rows = synth()
    for r in rows:
        for k in ROOMS:
            r["G_" + k] = 19.0
        r["curve"] = 32 - 0.5 * r["to"]
    params = {k: H.RoomParams(TRUE[k], 0.1, 1.0, 100) for k in ROOMS}
    end = rows[-1]["t"] - 3600
    e = H.replay_day(rows, ROOMS, params, {"a": 0.1, "b": 0.1}, H.CopMap(), end - 86400, end)
    assert e and e["kwh_gemeten"] > 0 and e["kwh_huidige_regeling_model"] > 0
    assert 0.5 < e["kwh_huidige_regeling_model"] / e["kwh_gemeten"] < 2.0


def test_odd_drops_are_skipped():
    rows = synth()
    i = len(rows) // 2
    for j in range(i, i + 4):
        rows[j]["T_a"] -= 1.5                     # raam open
    bad = H._odd(rows, "a")
    assert i - 1 in bad and i in bad
    starts = H._starts(rows, "a", rows[0]["t"], rows[-1]["t"], 1, 16)
    assert all(not (s <= i <= s + 16) for s in starts)


def test_euro_objective_moves_heat_to_cheap_hours():
    """Zelfde weer, maar 's middags dure stroom: in de euro-stand wordt er minder in de dure uren gestookt."""
    rows = synth()
    params = {k: H.RoomParams(TRUE[k], 0.1, 1.0, 100) for k in ROOMS}
    t0 = rows[-96]["t"]
    hours = [{"t": t0 + h * 3600, "to": 3.0, "sun": 0.0} for h in range(24)]
    prices = [0.45 if 8 <= h < 14 else 0.25 for h in range(24)]

    def plan(obj):
        pi = H.PlanInput(now=t0, rooms=ROOMS, names={k: k for k in ROOMS}, temps={k: 19.2 for k in ROOMS},
                         tms={k: 19.2 for k in ROOMS}, params=params, emitters={"a": 0.1, "b": 0.1},
                         targets=[{"a": 19.0, "b": 19.0}] * 24, hours=hours, curve=[33] * 24,
                         prices=prices, co2=[300] * 24, objective=obj)
        return H.make_plan(pi, H.CopMap())

    kwh, eur = plan(H.OBJ_KWH), plan(H.OBJ_EUR_KWH)
    dear_kwh = sum(kwh["plan"].el_h[h] for h in range(8, 14))
    dear_eur = sum(eur["plan"].el_h[h] for h in range(8, 14))
    assert eur["plan"].eur <= kwh["plan"].eur + 1e-6 and dear_eur <= dear_kwh + 1e-6
    assert eur["plan"].viol == 0 and eur["plan"].co2_kg is not None


def test_plan_respects_price_block():
    rows = synth()
    params = {k: H.RoomParams(TRUE[k], 0.1, 1.0, 100) for k in ROOMS}
    t0 = rows[-96]["t"]
    hours = [{"t": t0 + h * 3600, "to": 3.0, "sun": 0.0} for h in range(24)]
    prices = [1.2 if 8 <= h < 14 else 0.25 for h in range(24)]
    pi = H.PlanInput(now=t0, rooms=ROOMS, names={k: k for k in ROOMS}, temps={k: 19.2 for k in ROOMS},
                     tms={k: 19.2 for k in ROOMS}, params=params, emitters={"a": 0.1, "b": 0.1},
                     targets=[{"a": 19.0, "b": 19.0}] * 24, hours=hours, curve=[33] * 24,
                     prices=prices, co2=[300] * 24, block_price=0.5)
    res = H.make_plan(pi, H.CopMap())
    assert all(res["plan"].el_h[h] == 0 for h in range(8, 14))
    assert all(res["base"].el_h[h] == 0 for h in range(8, 14))
