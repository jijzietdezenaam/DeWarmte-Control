"""Tests voor V4 punt 8: sensorkalibratie."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import calibration as C  # noqa: E402


def test_hand_reading_sets_offset_and_averages():
    c = C.Calibration()
    t = 1_800_000_000.0
    for i in range(10):
        assert c.apply("k", t + i * 60, 19.0) == 19.0
    assert abs(c.add_reference("k", t + 600, 19.6) - 0.6) < 1e-9
    assert c.apply("k", t + 660, 19.0) == 19.6
    for i in range(10):
        c.apply("k", t + 4000 + i * 60, 20.0)
    assert abs(c.add_reference("k", t + 4600, 20.2) - 0.4) < 1e-9          # gemiddelde (0.6 + 0.2)/2
    c2 = C.Calibration(c.export())
    assert abs(c2.offset("k", t + 5000) - 0.4) < 1e-9
    c2.clear("k")
    assert c2.offset("k", t + 5000) == 0.0
    assert C.Calibration().add_reference("x", t, 20.0) is None              # geen sensorwaarde


def test_shift_against_trv_and_stuck_sensor():
    c = C.Calibration()
    t0 = time.mktime((2026, 11, 2, 12, 0, 0, 0, 0, -1))
    for day in range(6):
        diff = 0.3 if day < 5 else 1.6                                       # dag 6: sensor ineens 1,3 K anders
        for i in range(60):
            c.feed_trv("k", t0 + day * 86400 + i * 60, 19.0 + diff, 19.0)
    p = c.problems("k", "Kamer", t0 + 5 * 86400 + 3600)
    assert any("verschoven" in x for x in p), p
    c.apply("k", t0, 18.7)
    assert any("vast" in x for x in c.problems("k", "Kamer", t0 + 9 * 3600))
    assert not any("vast" in x for x in c.problems("k", "Kamer", t0 + 9 * 3600, valve_moving=False))
    assert c.summary("k", t0)["verschil_met_trv_k"] is not None
