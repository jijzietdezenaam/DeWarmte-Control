"""V4 punt 12: kamers als HA-subitems ('kaart per kamer') in plaats van de tekstregel (puur Python).

Elk subitem van type `room` heeft een dict met velden. Intern werkt de regeling nog steeds met de tekstregel
(rooms.parse_room_config, occupancy.parse, planner.parse_schedules): `effective_cfg` bouwt die regels uit de
subitems, zodat er maar één pad is en de oude tekstregel als reserve kan blijven staan.
"""
from __future__ import annotations

try:
    from .const import CONF_CAPPED, CONF_ROOM_CFG, CONF_ROOMS, CONF_SCHEDULES, CONF_TRV_ROOMS
except ImportError:                    # los getest zonder pakket
    from const import CONF_CAPPED, CONF_ROOM_CFG, CONF_ROOMS, CONF_SCHEDULES, CONF_TRV_ROOMS

ROOM = "room"


def _n(x) -> str:
    return f"{float(x):g}".replace(".", ",")


def to_line(d: dict) -> str:
    """Subitem-data → regel voor rooms.parse_room_config (met bezetting/slaaptijden voor occupancy.parse)."""
    p = [d["key"], d.get("name") or d["key"], d.get("sensor") or "", d.get("trv") or "", d.get("opening") or "",
         d.get("closing") or "", _n(d.get("day", 20)), _n(d.get("night", 18))]
    if d.get("fan"):
        p.append(d["fan"])
    if d.get("away_day") is not None:
        ad = d["away_day"]
        an = d.get("away_night") if d.get("away_night") is not None else ad
        p.append(f"afwezig={_n(ad)}/{_n(an)}")
    elif d.get("away") is not None:
        p.append(f"afwezig={_n(d['away'])}")
    if d.get("price_down") is not None:
        p.append(f"duur={_n(d['price_down'])}")
    if d.get("floor") is not None:
        p.append(f"min={_n(d['floor'])}")
    if d.get("cold_day") is not None:
        cn = d.get("cold_night") if d.get("cold_night") is not None else d["cold_day"]
        p.append(f"koud={_n(d['cold_day'])}/{_n(cn)}@{_n(d.get('cold_below') or 0)}")
    if d.get("kid"):
        p.append("kind")
    if d.get("windows"):
        p.append("raam=" + ",".join(d["windows"]))
    if d.get("radiator"):
        p.append(f"rad={d['radiator']}")
    if d.get("occ_kind") in ("bed", "camera") and d.get("occ_entities"):
        p.append(f"bezet={d['occ_kind']}:" + ",".join(d["occ_entities"]))
    if d.get("sleep"):
        p.append(f"slaap={d['sleep'].replace(' ', '')}")
    if d.get("sleep_weekend"):
        p.append(f"slaap_weekend={d['sleep_weekend'].replace(' ', '')}")
    return " | ".join(p)


def to_schedule(d: dict) -> str | None:
    if d.get("warm_temp") is None or not (d.get("warm_periods") or "").strip():
        return None
    t = _n(d["warm_temp"]) + (f"/{_n(d['warm_temp_cold'])}" if d.get("warm_temp_cold") is not None else "")
    return f"{d['key']} | {t} | {d['warm_periods'].strip()}"


def _num(s: str) -> float:
    return float(s.strip().replace(",", "."))


def from_text(room_text: str | None, schedules_text: str | None, trv_rooms: list | None = None,
              capped: list | None = None) -> list[dict]:
    """Oude tekstregels → subitem-data (voor het eenmalig overzetten)."""
    sched = {}
    for line in (schedules_text or "").replace(";", "\n").splitlines():
        parts = [x.strip() for x in line.split("|")]
        if len(parts) >= 3 and parts[0].startswith("climate."):
            sched[parts[0]] = parts
    out = []
    for line in (room_text or "").replace(";", "\n").splitlines():
        p = [x.strip() for x in line.split("|")]
        if len(p) < 8 or not p[0].startswith("climate."):
            continue
        try:
            d = {"key": p[0], "name": p[1] or p[0], "sensor": p[2] or None, "trv": p[3] or None,
                 "opening": p[4] or None, "closing": p[5] or None, "day": _num(p[6]), "night": _num(p[7])}
        except ValueError:
            continue
        for extra in p[8:]:
            k, _, v = extra.partition("=")
            k = k.strip().lower()
            try:
                if extra.startswith("fan."):
                    d["fan"] = extra
                elif k in ("kind", "kid", "kinderkamer"):
                    d["kid"] = True
                elif k in ("afwezig", "away") and "/" in v:
                    a, _, b = v.partition("/")
                    d["away_day"], d["away_night"] = _num(a), _num(b) if b.strip() else _num(a)
                elif k in ("afwezig", "away") and v:
                    d["away"] = _num(v)
                elif k in ("duur", "price") and v:
                    d["price_down"] = _num(v)
                elif k in ("min", "minimum") and v:
                    d["floor"] = _num(v)
                elif k in ("koud", "cold") and v:
                    temps, _, below = v.partition("@")
                    a, _, b = temps.partition("/")
                    d["cold_day"] = _num(a)
                    d["cold_night"] = _num(b) if b.strip() else _num(a)
                    d["cold_below"] = _num(below) if below.strip() else 0.0
                elif k in ("bezet", "occupancy") and v:
                    kind, _, ents = v.partition(":")
                    d["occ_kind"] = kind.strip().lower()
                    d["occ_entities"] = [e.strip() for e in ents.split(",") if e.strip()]
                elif k in ("raam", "window") and v:
                    d["windows"] = [e.strip() for e in v.split(",") if e.strip()]
                elif k in ("rad", "radiator") and v:
                    d["radiator"] = v.strip()
                elif k in ("slaap", "sleep") and v:
                    d["sleep"] = v.strip()
                elif k in ("slaap_weekend", "sleep_weekend") and v:
                    d["sleep_weekend"] = v.strip()
            except ValueError:
                continue
        s = sched.get(p[0])
        if s:
            warm, _, cold = s[1].partition("/")
            try:
                d["warm_temp"] = _num(warm)
                if cold.strip():
                    d["warm_temp_cold"] = _num(cold)
                d["warm_periods"] = " | ".join(s[2:])
            except ValueError:
                pass
        d["trv_sensor"] = p[0] in (trv_rooms or [])
        d["capped"] = p[0] in (capped or [])
        out.append({k: v for k, v in d.items() if v is not None})
    return out


def rooms_of(entry) -> list[dict]:
    subs = getattr(entry, "subentries", None) or {}
    return [dict(s.data) for s in subs.values() if getattr(s, "subentry_type", None) == ROOM and s.data.get("key")]


def effective_cfg(entry) -> dict:
    """Instellingen van de integratie, met de kamers uit de subitems (als die er zijn)."""
    cfg = {**entry.data, **entry.options}
    rooms = rooms_of(entry)
    if not rooms:
        return cfg
    cfg[CONF_ROOM_CFG] = "\n".join(to_line(d) for d in rooms)
    sch = [s for s in (to_schedule(d) for d in rooms) if s]
    keys = {d["key"] for d in rooms}
    # warme periodes van kamers die (nog) geen subitem zijn, blijven staan
    old = [ln for ln in (cfg.get(CONF_SCHEDULES) or "").replace(";", "\n").splitlines()
           if ln.strip() and ln.split("|")[0].strip() not in keys]
    cfg[CONF_SCHEDULES] = "\n".join(old + sch)
    cfg[CONF_TRV_ROOMS] = sorted({*(e for e in cfg.get(CONF_TRV_ROOMS) or [] if e not in keys),
                                  *(d["key"] for d in rooms if d.get("trv_sensor"))})
    cfg[CONF_CAPPED] = sorted({*(e for e in cfg.get(CONF_CAPPED) or [] if e not in keys),
                               *(d["key"] for d in rooms if d.get("capped"))})
    gone = {ln.split("|")[0].strip() for ln in (entry.options.get(CONF_ROOM_CFG) or entry.data.get(CONF_ROOM_CFG)
                                                 or "").replace(";", "\n").splitlines() if "|" in ln} - keys
    have = [e for e in cfg.get(CONF_ROOMS) or [] if e not in gone]
    cfg[CONF_ROOMS] = have + [k for k in sorted(keys) if k not in have]
    return cfg
