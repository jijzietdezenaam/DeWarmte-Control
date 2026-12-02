"""Tests voor V4 punt 11: dagoverzicht."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import digest as G  # noqa: E402


def test_digest_groups_and_sends_once_a_day():
    d = G.Digest()
    t = time.mktime((2026, 12, 2, 6, 0, 0, 0, 0, -1))
    d.add(t, "Pendelen: 4 compressorstarts in het afgelopen uur")
    d.add(t + 3600, "Pendelen: 5 compressorstarts in het afgelopen uur")
    d.add(t + 3600, "Fans Woonkamer onbereikbaar")
    assert len(d.items) == 2
    assert not d.due(t + 3600, "07:30") and d.due(t + 5400, "07:30")
    title, text = d.build(t + 5400, ["Gisteren: 12 kWh"])
    assert "2 meldingen" in title and "2×" in text and "Gisteren" in text
    d.sent(t + 5400)
    assert not d.items and not d.due(t + 7200, "07:30")
    assert G.quiet(time.mktime((2026, 12, 2, 23, 0, 0, 0, 0, -1)))
    assert not G.quiet(time.mktime((2026, 12, 2, 12, 0, 0, 0, 0, -1)))
