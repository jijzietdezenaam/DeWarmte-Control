"""Tests voor V4 punt 13: maandrapport."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import monthly as M  # noqa: E402


def test_month_report_compares_and_formats():
    m = M.Monthly()
    t = time.mktime((2026, 11, 10, 12, 0, 0, 0, 0, -1))
    for i in range(120):
        m.feed_rooms(t + i * 60, {"k": {"name": "Woonkamer", "current": 19.0, "target": 20.0}})
    days = {f"2026-11-{d:02d}": {"gd": 12.0, "kwh": 10.0, "to": 6.0, "pt_kwh": 1.0, "eur": 3.0} for d in range(1, 31)}
    days.update({f"2026-10-{d:02d}": {"gd": 8.0, "kwh": 8.0, "to": 10.0, "pt_kwh": 1.0, "eur": 2.5} for d in range(1, 32)})
    m.build("2026-10", days, None, None, [])
    rep = m.build("2026-11", days, {"periode": "2026-11", "cop": 3.9, "cop_met_ontdooien": 3.6,
                                    "ontdooiverlies_pct": 7.7}, {"periode": "2026-11", "cop": 2.9},
                  [{"datum": "2026-11-05", "kwh_gemeten": 9.0, "kwh_huidige_regeling_model": 10.0}])
    assert rep["kwh_totaal"] == 330.0 and abs(rep["kwh_per_graaddag"] - 0.833) < 0.01
    assert rep["vorige_maand"]["kwh_per_graaddag"] == 1.0 and rep["comfort"]["Woonkamer"]["uren_te_koud"] == 2.0
    assert rep["v4"]["besparing_pct"] == 10
    title, text = M.Monthly.text(rep)
    assert "november 2026" in title and "-17 %" in text and "Pomp T 2.9" in text and "te koud" in text
    assert m.due(time.mktime((2026, 12, 1, 8, 0, 0, 0, 0, -1)), "07:30")
    assert not m.due(time.mktime((2026, 12, 2, 8, 0, 0, 0, 0, -1)), "07:30")
    m2 = M.Monthly(m.export())
    assert "2026-11" in m2.reports
