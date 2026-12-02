"""Tests voor V4 punt 10: kWh per graaddag."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import degreedays as D  # noqa: E402


def day_ts(i: int, h: int = 12) -> float:
    return time.mktime((2026, 11, 1 + i, h, 0, 0, 0, 0, -1))


def fill(g: D.DegreeDays, n: int, kwh_per_gd: float, start: int = 0, to: float = 5.0, support_kwh: float = 0.0):
    el = 1000.0
    for i in range(start, start + n):
        t0 = time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, -1)) + i * 86400
        day_gd = (18 - to) * D.weight(time.localtime(t0 + 43200).tm_mon)
        per = kwh_per_gd * day_gd / 96
        for q in range(96):
            el += per
            g.feed(t0 + q * 900, to, el, el * 3, support=False)
        if support_kwh:
            el += support_kwh
            g.feed(t0 + 96 * 900 - 1, to, el, el * 3, support=True)
    g.feed(time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, -1)) + (start + n) * 86400 + 60, to, el, el * 3, False)


def test_weighted_degree_days_and_ratio():
    assert D.gd(8.0, 1) == 11.0 and D.gd(8.0, 6) == 8.0 and D.gd(20.0, 1) == 0.0
    g = D.DegreeDays()
    fill(g, 20, 0.30, support_kwh=2.0)                     # bronondersteuning telt niet mee
    now = day_ts(20)
    assert abs(g.state(now) - 0.30) < 0.02
    s = g.summary(now, 0.25)
    assert s["dit_stookseizoen"] and s["voorspelling"]["kwh_rest_seizoen"] > 0
    assert s["voorspelling"]["kosten_rest_seizoen_eur"] > 0
    g2 = D.DegreeDays(g.export())
    assert g2.days == g.days


def test_marks_and_worse_alert():
    g = D.DegreeDays()
    fill(g, 28, 0.30)
    g.mark(day_ts(28, 0) + 60, "kelderplafond geïsoleerd")
    fill(g, 10, 0.40, start=28)                             # slechter (bijv. lucht in het systeem)
    now = day_ts(38)
    eff = g.summary(now, None)["aanpassingen"][0]
    assert eff["aanpassing"].startswith("kelder") and eff["verschil_pct"] > 20
    assert g.problem(now) and "hoger" in g.problem(now)
    g.add_day("2026-10-01", 10.0, 3.0)
    assert g.days["2026-10-01"]["gd"] == 8.0
