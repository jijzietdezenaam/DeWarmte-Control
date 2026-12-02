"""V4 punt 6: thuiskomst leren en afstand tot huis (puur Python, geen Home Assistant-imports).

* Arrivals – leert uit de personen (iemand thuis / niemand thuis) per weekdag hoe laat jullie meestal thuiskomen.
  Alleen echte afwezigheid telt: minstens 2 uur en hooguit 16 uur weg, vertrek en thuiskomst op dezelfde dag.
  De verwachting is voorwaardelijk: wie om 17:00 nog weg is, krijgt de mediaan van de thuiskomsten ná 17:00,
  bij voorkeur van dagen met een vergelijkbare vertrektijd (ochtend weg = werk, avond weg = avondje uit).
* Approach – volgt per persoon de afstand tot huis (GPS van de app). Rijdt iemand duidelijk richting huis,
  dan wordt de thuiskomst geschat uit afstand en snelheid.
* effective_return – combineert beide: richting huis → schatting; anders de geleerde tijd, maar nooit eerder
  dan je er vanaf je huidige plek redelijkerwijs kunt zijn (zo schuift opwarmen vanzelf op bij overwerk).
"""
from __future__ import annotations

import math
import time

MIN_AWAY_S = 2 * 3600
MAX_AWAY_S = 16 * 3600
KEEP_DAYS = 56                 # 8 weken
MIN_RECORDS = 3
DEP_WINDOW_H = 3.0             # vertrek binnen 3 uur van nu-vertrek telt als 'vergelijkbaar'
V_TYPICAL = 50.0               # km/u hemelsbreed, voor 'hoe laat kan je er op zijn zijn'
NEAR_KM = 2.0                  # dichterbij telt niet als 'ver weg'
HEADING_KM = 1.0               # zoveel dichterbij gekomen binnen het venster = onderweg naar huis
WINDOW_S = 30 * 60
MARGIN_S = 5 * 60              # parkeren, uitstappen


def _h(ts: float) -> float:
    lt = time.localtime(ts)
    return lt.tm_hour + lt.tm_min / 60 + lt.tm_sec / 3600


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _fmt(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


class Arrivals:
    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.rec: list[dict] = list(st.get("rec") or [])
        self.away_since: float | None = st.get("away_since")
        self.explicit_away: bool = bool(st.get("explicit_away"))   # 'Weg' / 'Hele dag': geen geleerde thuiskomst

    def export(self) -> dict:
        return {"rec": self.rec, "away_since": self.away_since, "explicit_away": self.explicit_away}

    def set_explicit_away(self) -> None:
        """Expliciet weg gemeld: tot iemand thuiskomt niet opwarmen op het geleerde ritme."""
        self.explicit_away = True

    def event(self, ts: float, any_home: bool) -> None:
        if not any_home:
            if self.away_since is None:
                self.away_since = ts
            return
        if self.away_since is None:                      # (nog) niet weggeweest: 'Weg' vóór vertrek blijft staan
            return
        self.explicit_away = False                       # thuisgekomen: expliciet-weg vervalt
        dep, self.away_since = self.away_since, None
        dur = ts - dep
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        if MIN_AWAY_S <= dur <= MAX_AWAY_S and time.strftime("%Y-%m-%d", time.localtime(dep)) == day:
            self.rec = [r for r in self.rec if not (r["d"] == day and abs(r["arr"] - _h(ts)) < 0.01)]
            self.rec.append({"d": day, "wd": time.localtime(ts).tm_wday, "dep": round(_h(dep), 2),
                             "arr": round(_h(ts), 2)})
            cutoff = time.strftime("%Y-%m-%d", time.localtime(ts - KEEP_DAYS * 86400))
            self.rec = [r for r in self.rec if r["d"] >= cutoff][-200:]

    def _pool(self, wd: int) -> list[dict]:
        same = [r for r in self.rec if r["wd"] == wd]
        if len(same) >= MIN_RECORDS:
            return same
        kind = [r for r in self.rec if (r["wd"] >= 5) == (wd >= 5)]
        return kind if len(kind) >= MIN_RECORDS else []

    def expected(self, now: float) -> float | None:
        """Verwachte thuiskomst vandaag (epoch), gegeven dat iedereen nu (nog) weg is."""
        if self.away_since is None or self.explicit_away:
            return None
        h = _h(now)
        pool = self._pool(time.localtime(now).tm_wday)
        dep = _h(self.away_since) if now - self.away_since < 20 * 3600 else None
        if dep is not None:                              # vergelijkbaar vertrek (ochtend ↔ werk, avond ↔ avond)
            like = [r for r in pool if abs(r["dep"] - dep) <= DEP_WINDOW_H]
            if len([r for r in like if r["arr"] >= h - 0.25]) >= 2:
                pool = like
        later = [r["arr"] for r in pool if r["arr"] >= h - 0.25]
        if len(later) < 2:
            return None
        arr = max(_median(later), h)
        return now + (arr - h) * 3600

    def summary(self) -> dict:
        """Per weekdag: thuiskomst na een vertrek vóór 12:00 (werk/overdag) en na een vertrek 's middags/avonds."""
        names = ("ma", "di", "wo", "do", "vr", "za", "zo")

        def med(rs):
            if not rs:
                return None
            a = _median([r["arr"] for r in rs])
            return f"{int(a):02d}:{int(round(a % 1 * 60)) % 60:02d} ({len(rs)}x)"

        out = {}
        for wd, n in enumerate(names):
            pool = self._pool(wd)
            day = [r for r in pool if r["dep"] < 12]
            eve = [r for r in pool if r["dep"] >= 12]
            out[n] = {"overdag_weg": med(day), "middag_avond_weg": med(eve)} if pool else None
        return out


class Approach:
    """Afstand tot huis per persoon; richting huis = binnen 30 min minstens 1 km dichterbij gekomen."""

    def __init__(self) -> None:
        self.pts: dict[str, list[tuple[float, float]]] = {}

    def update(self, who: str, ts: float, km: float | None) -> None:
        if km is None:
            self.pts.pop(who, None)
            return
        pts = [p for p in self.pts.get(who, []) if ts - p[0] <= WINDOW_S and p[0] < ts]
        pts.append((ts, km))
        self.pts[who] = pts

    def state(self, who: str, now: float) -> tuple[float | None, bool, float | None]:
        """(afstand km, richting huis, snelheid km/u)."""
        pts = [p for p in self.pts.get(who, []) if now - p[0] <= 2 * WINDOW_S]
        if not pts:
            return None, False, None
        t1, d1 = pts[-1]
        old = [p for p in pts if t1 - p[0] >= 300 and t1 - p[0] <= WINDOW_S]
        if not old or d1 <= NEAR_KM or now - t1 > WINDOW_S:
            return d1, False, None
        t0, d0 = old[0]
        if d0 - d1 < HEADING_KM:
            return d1, False, None
        speed = min(100.0, max(20.0, (d0 - d1) / ((t1 - t0) / 3600)))
        return d1, True, speed

    def summary(self, now: float) -> dict:
        out = {}
        for who in self.pts:
            d, head, v = self.state(who, now)
            if d is not None:
                out[who] = {"afstand_km": round(d, 1), "richting_huis": head,
                            "snelheid_kmu": None if v is None else round(v)}
        return out


def effective_return(now: float, expected: float | None,
                     people: list[tuple[float | None, bool, float | None]]) -> tuple[float, str] | None:
    """Verwachte thuiskomst (epoch) en uitleg, of None (geen verwachting: afwezig blijven)."""
    etas = [now + d / v * 3600 + MARGIN_S for d, head, v in people if head and d is not None and v]
    if etas:
        eta = min(etas)
        return eta, f"onderweg naar huis, ±{_fmt(eta)}"
    if expected is None:
        return None
    far = [d for d, _h_, _v in people if d is not None]
    if far and min(far) > NEAR_KM:
        soonest = now + min(far) / V_TYPICAL * 3600 + MARGIN_S
        if soonest > expected:
            return soonest, f"later dan meestal: nog {min(far):.0f} km weg (meestal thuis {_fmt(expected)})"
    return expected, f"meestal thuis om {_fmt(expected)}"
