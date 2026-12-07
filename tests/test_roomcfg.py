"""Tests voor V4 punt 12: kamerkaarten ⇄ tekstregel."""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "dewarmte"))
import roomcfg as R  # noqa: E402
from rooms import parse_room_config  # noqa: E402
from occupancy import parse as parse_occ  # noqa: E402
from planner import parse_schedules  # noqa: E402

TEXT = """climate.woonkamer_2 | Woonkamer | sensor.toilet | climate.woonkamer_trv | number.o1 | number.c1 | 20 | 19 | fan.jaga | afwezig=18/17,5 | duur=0,5 | min=17,5 | koud=19,5/18,5@3
climate.slaapkamer_klein | Slaapkamer klein | sensor.klein | climate.trv3 | number.o3 | number.c3 | 18,5 | 18,5 | afwezig=1 | duur=1 | min=17,5 | kind | raam=binary_sensor.raam_klein | bezet=camera:binary_sensor.nolan | slaap=20:00-07:00,13:00-15:00"""
SCHED = "climate.woonkamer_2 | 21/20 | ma-vr 05:30-07:30, 20:00-22:30 | za-zo 08:00-10:00"


def test_round_trip_keeps_behaviour():
    rooms = R.from_text(TEXT, SCHED, ["climate.slaapkamer_klein"], ["climate.slaapkamer_klein"])
    assert rooms[1]["windows"] == ["binary_sensor.raam_klein"]
    assert len(rooms) == 2 and rooms[1]["kid"] and rooms[1]["trv_sensor"] and rooms[0]["warm_temp"] == 21.0
    subs = {i: types.SimpleNamespace(data=d, subentry_type="room") for i, d in enumerate(rooms)}
    entry = types.SimpleNamespace(data={}, options={"room_control_config": TEXT, "warm_periods": SCHED,
                                                     "rooms": ["climate.woonkamer_2"]}, subentries=subs)
    cfg = R.effective_cfg(entry)
    assert parse_room_config(cfg["room_control_config"]) == parse_room_config(TEXT)
    assert [(o.key, o.kind, o.entities, o.fixed) for o in parse_occ(cfg["room_control_config"])] == \
        [(o.key, o.kind, o.entities, o.fixed) for o in parse_occ(TEXT)]
    assert parse_schedules(cfg["warm_periods"]) == parse_schedules(SCHED)
    assert cfg["rooms"] == ["climate.woonkamer_2", "climate.slaapkamer_klein"]
    assert cfg["trv_sensor_rooms"] == ["climate.slaapkamer_klein"]
    # kamer verwijderd: verdwijnt ook uit de lijst
    entry.subentries = {0: subs[0]}
    cfg2 = R.effective_cfg(entry)
    assert "climate.slaapkamer_klein" not in cfg2["rooms"] and len(parse_room_config(cfg2["room_control_config"])) == 1


def test_no_subentries_keeps_text():
    entry = types.SimpleNamespace(data={}, options={"room_control_config": TEXT}, subentries={})
    assert R.effective_cfg(entry)["room_control_config"] == TEXT


def test_subviews_merge_keeps_own_views():
    import importlib.util
    spec = importlib.util.spec_from_file_location("dwinit_helpers", os.path.join(
        os.path.dirname(__file__), "..", "custom_components", "dewarmte", "__init__.py"))
    src = open(spec.origin).read()
    ns: dict = {}
    exec(src[src.index('PREFIX = "dw-"'):src.index("async def _write_into")], ns)
    content = {"views": [{"title": "Overzicht", "path": "overzicht", "cards": []}, {"title": "Plan", "path": "plan"}]}
    cfg = {"views": [{"path": "home"}, {"path": "dw-oud"}, {"path": "klimaat"}]}
    new = ns["merge_views"](cfg, ns["subviews"](content, "dashboard-thuis"))
    paths = [v["path"] for v in new["views"]]
    assert paths == ["home", "klimaat", "dw-overzicht", "dw-plan"]
    assert new["views"][2]["subview"] and new["views"][2]["back_path"] == "/dashboard-thuis/klimaat"


def test_radiator_roundtrip():
    d = {"key": "climate.w", "name": "W", "sensor": "sensor.t", "trv": "climate.trv", "opening": "number.o",
         "closing": "number.c", "day": 20, "night": 19, "fan": "fan.j", "radiator": "sensor.jaga"}
    line = R.to_line(d)
    assert "rad=sensor.jaga" in line
    back = R.from_text(line, "")[0]
    assert back["radiator"] == "sensor.jaga"
