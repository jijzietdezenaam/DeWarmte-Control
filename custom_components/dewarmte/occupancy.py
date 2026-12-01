"""V4 punt 5: kamers op bezetting (puur Python, geen Home Assistant-imports).

Per kamer één of meer aan/uit-sensoren met een soort:
  * bed     – bedsensor: aan = iemand ligt in bed. Bezet zolang iemand in bed ligt; de bedtijd en opstaantijd
              worden geleerd (mediaan van de laatste 14 nachten, apart voor werkdagen en weekend).
  * camera  – persoonsdetectie (bijv. Reolink): ziet vooral wakkere kinderen. Bezet tot 30 min na de laatste
              detectie. Het slaapritme wordt geleerd uit de laatste detectie 's avonds en de eerste 's ochtends;
              daartussen slaapt het kind en is de kamer dus ook bezet.

Buiten het (geleerde) slaapvenster en zonder actuele detectie is de kamer 'niet bezet': dan geldt het
afwezig-doel van die kamer. Het slaapvenster begint `lead_h` uur eerder, zodat de kamer op tijd warm is.
Zolang er te weinig nachten geleerd zijn, telt de kamer als bezet (zoals vóór V4).

Vaste slaaptijden (`slaap=20:00-07:00,13:00-15:00`, optioneel `slaap_weekend=…`) gaan vóór het geleerde
ritme: handig als een camera 's nachts niets ziet. Een lange slaap (≥ 4 uur) warmt `lead_h` uur vooraf op,
een dutje een half uur. Een camera of bedsensor erbij houdt de kamer daarnaast live bezet.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

HOLD_CAMERA_S = 1800          # na de laatste persoonsdetectie nog 30 min bezet
MIN_NIGHTS = 5                # zoveel geleerde nachten nodig voordat het slaapvenster telt
KEEP_NIGHTS = 14
NAP_LEAD_H = 0.5              # dutje: zoveel uur vooraf opwarmen
LONG_SLEEP_H = 4.0            # kortere vaste slaap telt als dutje
EVENING = (17.0, 26.0)        # bedtijd zoeken tussen 17:00 en 02:00 (uren > 24 = na middernacht)
MORNING = (4.0, 12.0)         # opstaan zoeken tussen 04:00 en 12:00


@dataclass
class OccCfg:
    key: str
    kind: str                 # "bed", "camera" of "vast" (alleen vaste slaaptijden)
    entities: list[str]
    fixed: list[tuple[float, float]] | None = None       # vaste slaaptijden (van, tot) in uren
    fixed_we: list[tuple[float, float]] | None = None    # idem in het weekend (anders `fixed`)


def _hours(ts: float) -> float:
    lt = time.localtime(ts)
    return lt.tm_hour + lt.tm_min / 60


def _night_key(ts: float) -> str:
    """Nacht wordt genoemd naar de avond waarop hij begint (vóór 12:00 hoort bij de vorige avond)."""
    return time.strftime("%Y-%m-%d", time.localtime(ts - 12 * 3600))


def _weekend(night: str) -> bool:
    """Weekendnacht: vrijdag- en zaterdagavond (de ochtend erna is vrij)."""
    return time.strptime(night, "%Y-%m-%d").tm_wday in (4, 5)


def _day_weekend(ts: float) -> bool:
    return time.localtime(ts).tm_wday >= 5


def _span(a: float, b: float) -> float:
    return (b - a) % 24 or 24.0


def _median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


class Occupancy:
    def __init__(self, cfgs: list[OccCfg], st: dict | None = None, lead_h: float = 1.5) -> None:
        st = st or {}
        self.cfgs = {c.key: c for c in cfgs}
        self.lead_h = lead_h
        # per kamer: nacht -> {"bed": uur, "op": uur} (uren als 0-36; >24 = na middernacht)
        self.nights: dict[str, dict[str, dict]] = {k: dict(v) for k, v in (st.get("nights") or {}).items()}
        self.last_on: dict[str, float] = dict(st.get("last_on") or {})
        self.on_now: dict[str, bool] = {}

    def export(self) -> dict:
        return {"nights": self.nights, "last_on": self.last_on}

    # ------------------------------------------------------------------ leren uit gebeurtenissen
    def event(self, key: str, ts: float, on: bool) -> None:
        """Een sensor van kamer `key` ging aan (on=True) of uit op tijdstip ts."""
        cfg = self.cfgs.get(key)
        if cfg is None:
            return
        h = _hours(ts)
        night = _night_key(ts)
        hx = h + 24 if h < 12 else h          # avond 17..23 blijft, na middernacht 24..36
        rec = self.nights.setdefault(key, {}).setdefault(night, {})
        if cfg.kind == "bed":
            if on and EVENING[0] <= hx <= EVENING[1] and "bed" not in rec:
                rec["bed"] = round(hx, 2)       # eerste keer in bed op die avond
            if not on and MORNING[0] + 24 <= hx <= MORNING[1] + 24:
                rec["op"] = round(hx - 24, 2)    # laatste keer uit bed die ochtend (wordt overschreven)
        else:
            if on and EVENING[0] <= hx <= EVENING[1]:
                rec["bed"] = round(hx, 2)       # laatste detectie 's avonds ≈ naar bed (wordt overschreven)
            if on and MORNING[0] + 24 <= hx <= MORNING[1] + 24 and "op" not in rec:
                rec["op"] = round(hx - 24, 2)    # eerste detectie 's ochtends ≈ opstaan
        if on:
            self.last_on[key] = ts
        n = self.nights[key]
        for old in sorted(n)[:-KEEP_NIGHTS]:
            del n[old]

    def set_now(self, key: str, any_on: bool, ts: float) -> None:
        self.on_now[key] = any_on
        if any_on:
            self.last_on[key] = ts

    # ------------------------------------------------------------------ slaapvenster
    def window(self, key: str, weekend: bool) -> tuple[float, float] | None:
        """Geleerd slaapvenster (bedtijd, opstaan) in uren; bedtijd kan > 24 zijn."""
        recs = [r for n, r in (self.nights.get(key) or {}).items() if _weekend(n) == weekend]
        if len([r for r in recs if "bed" in r and "op" in r]) < MIN_NIGHTS:
            recs = list((self.nights.get(key) or {}).values())          # te weinig: alle nachten samen
        full = [r for r in recs if "bed" in r and "op" in r]
        if len(full) < MIN_NIGHTS:
            return None
        return _median([r["bed"] for r in full]), _median([r["op"] for r in full])

    def occupied(self, key: str, ts: float, live: bool = True) -> tuple[bool, str]:
        """Is de kamer op tijdstip ts (nu of in de toekomst) bezet? live=False: alleen het geleerde ritme."""
        cfg = self.cfgs.get(key)
        if cfg is None:
            return True, ""
        if live:
            if self.on_now.get(key):
                return True, "bezet (bed)" if cfg.kind == "bed" else "bezet (camera ziet iemand)"
            if cfg.kind == "camera" and ts - self.last_on.get(key, 0) < HOLD_CAMERA_S:
                return True, "bezet (camera, net nog gezien)"
        h = _hours(ts)
        if cfg.fixed:
            return self._fixed(cfg, ts, h)
        night = _night_key(ts)
        win = self.window(key, _weekend(night))
        if win is None:
            return True, "bezetting nog aan het leren"
        bed, up = win
        hx = h + 24 if h < 12 else h
        start = bed - self.lead_h
        if start <= hx <= up + 24:
            return True, f"slaaptijd {_fmt(bed)}–{_fmt(up)}"
        return False, f"niet bezet (slaaptijd {_fmt(bed)}–{_fmt(up)})"

    def _fixed(self, cfg: OccCfg, ts: float, h: float) -> tuple[bool, str]:
        """Vaste slaaptijden; een venster over middernacht hoort bij de dag waarop het begint."""
        def wins(t):
            return (cfg.fixed_we or cfg.fixed) if _day_weekend(t) else cfg.fixed
        today, yesterday = wins(ts), wins(ts - 86400)
        for a, b in today:
            lead = self.lead_h if _span(a, b) >= LONG_SLEEP_H else NAP_LEAD_H
            start = a - lead
            if a < b:                                   # binnen één dag (dutje of ochtend)
                if start <= h < b:
                    return True, f"slaaptijd {_fmt(a)}–{_fmt(b)}"
            elif h >= start or (start < 0 and h >= start + 24):
                return True, f"slaaptijd {_fmt(a)}–{_fmt(b)}"
        for a, b in yesterday:
            if a > b and h < b:                          # staart van de nacht van gisteren
                return True, f"slaaptijd {_fmt(a)}–{_fmt(b)}"
        txt = ", ".join(f"{_fmt(a)}–{_fmt(b)}" for a, b in today)
        return False, f"niet bezet (slaaptijd {txt})"

    def summary(self) -> dict:
        out = {}
        for key, cfg in self.cfgs.items():
            wd, we = self.window(key, False), self.window(key, True)
            out[key] = {"soort": cfg.kind, "sensoren": cfg.entities,
                        "nachten_geleerd": len([r for r in (self.nights.get(key) or {}).values()
                                                if "bed" in r and "op" in r]),
                        "werkdag": None if wd is None else f"{_fmt(wd[0])}–{_fmt(wd[1])}",
                        "weekend": None if we is None else f"{_fmt(we[0])}–{_fmt(we[1])}",
                        "nu_gezien": bool(self.on_now.get(key))}
            if cfg.fixed:
                out[key]["vaste_slaaptijden"] = ", ".join(f"{_fmt(a)}–{_fmt(b)}" for a, b in cfg.fixed)
                if cfg.fixed_we:
                    out[key]["vaste_slaaptijden_weekend"] = ", ".join(
                        f"{_fmt(a)}–{_fmt(b)}" for a, b in cfg.fixed_we)
        return out


def _fmt(h: float) -> str:
    h = h % 24
    return f"{int(h):02d}:{int(round((h % 1) * 60)) % 60:02d}"


def _times(val: str) -> list[tuple[float, float]]:
    out = []
    for part in val.split(","):
        a, _, b = part.strip().partition("-")
        try:
            ha, ma = (a.strip().replace(".", ":").split(":") + ["0"])[:2]
            hb, mb = (b.strip().replace(".", ":").split(":") + ["0"])[:2]
            x, y = int(ha) + int(ma) / 60, int(hb) + int(mb) / 60
        except ValueError:
            continue
        if 0 <= x < 24 and 0 <= y <= 24 and x != y:
            out.append((x, y % 24))
    return out


def parse(text: str | None) -> list[OccCfg]:
    """Uit de kamerinstelling: `bezet=bed:binary_sensor.a,binary_sensor.b`, `bezet=camera:binary_sensor.c`
    en/of `slaap=20:00-07:00,13:00-15:00` (optioneel `slaap_weekend=…`)."""
    out: list[OccCfg] = []
    for line in (text or "").replace(";", "\n").splitlines():
        p = [x.strip() for x in line.split("|")]
        if len(p) < 8 or not p[0].startswith("climate."):
            continue
        kind, ents, fixed, fixed_we = None, [], None, None
        for extra in p[8:]:
            key, _, val = extra.partition("=")
            key = key.strip().lower()
            if key in ("bezet", "occupancy") and val:
                k, _, e = val.partition(":")
                k = k.strip().lower()
                if k in ("bed", "camera") and e.strip():
                    kind, ents = k, [x.strip() for x in e.split(",") if x.strip()]
            elif key in ("slaap", "sleep") and val:
                fixed = _times(val) or None
            elif key in ("slaap_weekend", "sleep_weekend") and val:
                fixed_we = _times(val) or None
        if kind is None and fixed:
            kind = "vast"
        if kind is not None:
            out.append(OccCfg(p[0], kind, ents, fixed, fixed_we if fixed else None))
    return out
