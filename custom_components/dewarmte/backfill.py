"""V4: kwartierpunten uit de recorder halen, zodat het huismodel meteen op je eigen verleden kan leren.

Gebruikt de 5-minutenstatistieken (temperaturen, vermogens) en de toestandsgeschiedenis (kleppen,
ontdooien, vermogensmodus, weer). Draait één keer bij het opstarten als er nog te weinig eigen punten zijn.
"""
from __future__ import annotations

import bisect
import logging
from datetime import datetime, timezone

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period

from .house import SLOT_S, sun_index

_LOGGER = logging.getLogger(__name__)


def _ts(x) -> float:
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, datetime):
        return x.timestamp()
    return datetime.fromisoformat(str(x)).timestamp()


def _num(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class _Series:
    """Stapfunctie uit de toestandsgeschiedenis: waarde op tijdstip t."""

    def __init__(self, states: list) -> None:
        self.t: list[float] = []
        self.s: list = []
        for st in states or []:
            t = st.last_changed.timestamp() if hasattr(st, "last_changed") else _ts(st.get("last_changed"))
            self.t.append(t)
            self.s.append(st)

    def at(self, t: float):
        i = bisect.bisect_right(self.t, t) - 1
        return self.s[i] if i >= 0 else None


def _state(st) -> str | None:
    if st is None:
        return None
    return st.state if hasattr(st, "state") else st.get("state")


def _attr(st, key):
    if st is None:
        return None
    attrs = st.attributes if hasattr(st, "attributes") else (st.get("attributes") or {})
    return attrs.get(key)


async def async_load(hass, start: float, end: float, ids: dict, rooms: list[dict], weather: str | None,
                     lat: float, lon: float) -> list[dict]:
    """ids: {'to','ts','q','p','f','flow','defrost','support','mode'} → entity_id.
    rooms: [{'key','sensor','opening'}]. Geeft kwartierpunten in het formaat van house.Samples."""
    inst = get_instance(hass)
    t0 = datetime.fromtimestamp(start, timezone.utc)
    t1 = datetime.fromtimestamp(end, timezone.utc)
    stat_ids = {ids[k] for k in ("to", "ts", "q", "p", "f", "flow") if ids.get(k)}
    stat_ids |= {r["sensor"] for r in rooms if r.get("sensor")}
    stats = await inst.async_add_executor_job(
        statistics_during_period, hass, t0, t1, stat_ids, "5minute", None, {"mean"})
    hist_ids = [ids[k] for k in ("defrost", "support", "mode") if ids.get(k)]
    hist_ids += [r["opening"] for r in rooms if r.get("opening")]
    hist = await inst.async_add_executor_job(
        lambda: get_significant_states(hass, t0, t1, hist_ids, None, True, False, False, True))
    whist = {}
    if weather:
        whist = await inst.async_add_executor_job(
            lambda: get_significant_states(hass, t0, t1, [weather], None, True, False, False, False))

    def mean_map(eid):
        out = {}
        for row in stats.get(eid, []) if eid else []:
            m = row.get("mean")
            if m is not None:
                out[int(_ts(row["start"]) // SLOT_S)] = out.get(int(_ts(row["start"]) // SLOT_S), []) + [m]
        return {k: sum(v) / len(v) for k, v in out.items()}

    M = {k: mean_map(ids.get(k)) for k in ("to", "ts", "q", "p", "f", "flow")}
    RT = {r["key"]: mean_map(r.get("sensor")) for r in rooms}
    H = {eid: _Series(hist.get(eid, [])) for eid in hist_ids}
    W = _Series(whist.get(weather, [])) if weather else None

    slots = sorted(set(M["to"]) & set(M["p"]))
    out = []
    for slot in slots:
        t = slot * SLOT_S
        mid = t + SLOT_S / 2
        defrost = _state(H[ids["defrost"]].at(mid)) == "on" if ids.get("defrost") in H else False
        support = _state(H[ids["support"]].at(mid)) == "on" if ids.get("support") in H else False
        mode = _state(H[ids["mode"]].at(mid)) if ids.get("mode") in H else None
        flowing = (M["flow"].get(slot) or 0) > 3 and not defrost
        w = W.at(mid) if W else None
        row = {"t": t, "to": round(M["to"][slot], 3), "p": round(M["p"][slot], 1),
               "q": None if slot not in M["q"] else round(M["q"][slot], 3),
               "f": None if slot not in M["f"] else round(M["f"][slot], 1),
               "defrost": 1.0 if defrost else 0.0, "dhw": 1.0 if support else 0.0,
               "silent": 1.0 if mode == "Stil" else 0.0,
               "wind": _num(_attr(w, "wind_speed")) or 0.0,
               "sun": sun_index(mid, lat, lon, _num(_attr(w, "cloud_coverage")))}
        if flowing and slot in M["ts"]:
            row["ts"] = round(M["ts"][slot], 2)
        for r in rooms:
            T = RT[r["key"]].get(slot)
            if T is not None:
                row["T_" + r["key"]] = round(T, 3)
            u = _num(_state(H[r["opening"]].at(mid))) if r.get("opening") in H else None
            row["u_" + r["key"]] = round((u or 0.0) / 100 * (1.0 if flowing else 0.0), 3)
        out.append(row)
    _LOGGER.info("V4: %d kwartierpunten uit de recorder geladen", len(out))
    return out
