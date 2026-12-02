"""Tests voor V4 punt 9: COP van Pomp T en het gunstigste tapwatermoment."""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import pomp_t as P  # noqa: E402


def run(pt, t0, src, top, cop, minutes=60):
    el = th = 0.0
    t = t0
    for m in range(minutes + 16):
        running = m < minutes
        if running:
            el += 1.0 / 60                          # 1 kW elektrisch
            th += cop / 60
        pt.feed(t, el + 100, th + 300, 1000.0 if running else 5.0, src, top, ao_running=src > 25)
        t += 60
    return t


def test_learns_source_dependence():
    pt = P.PtCop()
    t = 1_800_000_000.0
    for i in range(40):
        src = 18 + (i % 5) * 4                      # 18..34
        top = 42 + (i % 3) * 5
        true = math.exp(math.log(3.0) + 0.04 * (src - 20) - 0.025 * (top - 45))
        t = run(pt, t, src, top, true)
    assert len(pt.samples) > 60
    assert pt.cop(30, 45) > pt.cop(20, 45) > pt.cop(20, 55)
    assert abs(pt.coef[1] - 0.04) < 0.015
    pt2 = P.PtCop(pt.export())
    assert pt2.coef == [round(c, 5) for c in pt.coef]


def test_effective_rank_prefers_warm_source():
    pt = P.PtCop()
    pt.src_on, pt.src_off = 30.0, 20.0
    hours = [(0.25, True)] * 6 + [(0.24, False)] * 18       # iets duurder, maar dan stookt de warmtepomp
    rank_warm, cop_warm = P.effective_rank(0.25, 30.0, hours, pt)
    rank_cold, _ = P.effective_rank(0.24, 20.0, hours, pt)
    assert rank_warm < rank_cold and cop_warm > 3.0
    assert P.effective_rank(None, 30.0, hours, pt) == (None, None)
