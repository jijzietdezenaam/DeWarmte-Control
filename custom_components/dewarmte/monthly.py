"""V4 punt 13: maandrapport (puur Python).

Op de 1e van de maand (op de tijd van het dagoverzicht) een rapport over de vorige maand:
  * verbruik en kosten: kWh verwarming en tapwater, euro's; vergelijking met de maand ervoor en dezelfde maand
    vorig jaar (eerlijk per graaddag);
  * rendement: COP warmtepomp en Pomp T, ontdooiverlies, kWh per graaddag;
  * comfort: per kamer de gemiddelde temperatuur en de uren te koud (> 0,5 K onder doel) en te warm (> 1 K erboven);
  * besparing door V4: gemeten verbruik tegen wat de oude regeling volgens het huismodel had gebruikt.
"""
from __future__ import annotations

import time

COLD_K = 0.5
WARM_K = 1.0
MONTHS = ("januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september", "oktober",
          "november", "december")


def month_key(ts: float) -> str:
    return time.strftime("%Y-%m", time.localtime(ts))


def prev_month(key: str) -> str:
    y, m = int(key[:4]), int(key[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def label(key: str) -> str:
    return f"{MONTHS[int(key[5:7]) - 1]} {key[:4]}"


class Monthly:
    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.comfort: dict[str, dict[str, dict]] = {m: {r: dict(v) for r, v in rooms.items()}
                                                    for m, rooms in (st.get("comfort") or {}).items()}
        self.reports: dict[str, dict] = dict(st.get("reports") or {})
        self.last_sent: str | None = st.get("last_sent")
        self._last_feed = 0.0

    def export(self) -> dict:
        keep = sorted(self.comfort)[-3:]
        return {"comfort": {m: self.comfort[m] for m in keep}, "reports": {k: self.reports[k] for k in
                                                                           sorted(self.reports)[-26:]},
                "last_sent": self.last_sent}

    # ---------------------------------------------------------------- comfort per minuut
    def feed_rooms(self, now: float, rooms: dict[str, dict]) -> None:
        if now - self._last_feed < 55:
            return
        self._last_feed = now
        m = self.comfort.setdefault(month_key(now), {})
        for info in rooms.values():
            cur, tgt, name = info.get("current"), info.get("target"), info.get("name")
            if cur is None or name is None:
                continue
            r = m.setdefault(name, {"n": 0, "sum": 0.0, "cold": 0, "warm": 0})
            r["n"] += 1
            r["sum"] += cur
            if tgt is not None and cur < tgt - COLD_K:
                r["cold"] += 1
            if tgt is not None and cur > tgt + WARM_K:
                r["warm"] += 1

    # ---------------------------------------------------------------- rapport
    def due(self, now: float, at: str) -> bool:
        lt = time.localtime(now)
        try:
            hh, mm = (int(x) for x in at.split(":")[:2])
        except ValueError:
            hh, mm = 7, 30
        return lt.tm_mday == 1 and self.last_sent != month_key(now) and (lt.tm_hour, lt.tm_min) >= (hh, mm)

    def build(self, month: str, days: dict[str, dict], cop_ao: dict | None, cop_pt: dict | None,
              v4_energy: list[dict]) -> dict:
        md = {d: v for d, v in days.items() if d.startswith(month)}
        kwh = sum(v["kwh"] for v in md.values())
        pt = sum(v.get("pt_kwh") or 0.0 for v in md.values())
        eur = sum(v.get("eur") or 0.0 for v in md.values())
        g = sum(v["gd"] for v in md.values())
        rep = {"maand": month, "dagen": len(md), "kwh_verwarming": round(kwh, 1), "kwh_tapwater": round(pt, 1),
               "kwh_totaal": round(kwh + pt, 1), "eur": round(eur, 2) if eur else None,
               "graaddagen": round(g, 1), "kwh_per_graaddag": round(kwh / g, 3) if g >= 10 else None,
               "buiten_gem": round(sum(v["to"] for v in md.values()) / len(md), 1) if md else None}
        if cop_ao and cop_ao.get("periode") == month:
            rep.update(cop_warmtepomp=cop_ao.get("cop"), cop_met_ontdooien=cop_ao.get("cop_met_ontdooien"),
                       ontdooiverlies_pct=cop_ao.get("ontdooiverlies_pct"))
        if cop_pt and cop_pt.get("periode") == month:
            rep["cop_pomp_t"] = cop_pt.get("cop")
        rooms = {}
        for name, r in (self.comfort.get(month) or {}).items():
            if r["n"]:
                rooms[name] = {"gem": round(r["sum"] / r["n"], 1), "uren_te_koud": round(r["cold"] / 60, 1),
                               "uren_te_warm": round(r["warm"] / 60, 1)}
        rep["comfort"] = rooms
        ev = [e for e in v4_energy if str(e.get("datum", "")).startswith(month)]
        meas = sum(e.get("kwh_gemeten") or 0 for e in ev)
        base = sum(e.get("kwh_huidige_regeling_model") or 0 for e in ev)
        if ev and base > 0:
            rep["v4"] = {"dagen": len(ev), "kwh_gemeten": round(meas, 1), "kwh_oude_regeling_model": round(base, 1),
                         "besparing_kwh": round(base - meas, 1), "besparing_pct": round((base - meas) / base * 100)}
        for tag, other in (("vorige_maand", prev_month(month)), ("vorig_jaar", f"{int(month[:4]) - 1}{month[4:]}")):
            o = self.reports.get(other)
            if o:
                rep[tag] = {"maand": other, "kwh_per_graaddag": o.get("kwh_per_graaddag"), "eur": o.get("eur"),
                            "kwh_totaal": o.get("kwh_totaal")}
        self.reports[month] = {k: v for k, v in rep.items() if k not in ("vorige_maand", "vorig_jaar")}
        return rep

    @staticmethod
    def text(rep: dict) -> tuple[str, str]:
        title = f"DeWarmte maandrapport {label(rep['maand'])}"
        lines = [f"Verbruik: {rep['kwh_totaal']} kWh ({rep['kwh_verwarming']} verwarming, {rep['kwh_tapwater']} tapwater)"
                 + (f", ± € {rep['eur']:.0f}" if rep.get("eur") else "")]
        if rep.get("kwh_per_graaddag") is not None:
            line = f"Per graaddag: {rep['kwh_per_graaddag']:.2f} kWh bij {rep['graaddagen']:.0f} graaddagen"
            for tag, name in (("vorige_maand", "vorige maand"), ("vorig_jaar", "vorig jaar")):
                o = rep.get(tag) or {}
                if o.get("kwh_per_graaddag"):
                    pct = round((rep["kwh_per_graaddag"] / o["kwh_per_graaddag"] - 1) * 100)
                    line += f" · {name} {o['kwh_per_graaddag']:.2f} ({pct:+d} %)"
            lines.append(line)
        cops = []
        if rep.get("cop_warmtepomp"):
            cops.append(f"warmtepomp {rep['cop_warmtepomp']}")
        if rep.get("cop_pomp_t"):
            cops.append(f"Pomp T {rep['cop_pomp_t']}")
        if cops:
            lines.append("COP: " + ", ".join(cops) + (f" · ontdooiverlies {rep['ontdooiverlies_pct']} %"
                                                       if rep.get("ontdooiverlies_pct") is not None else ""))
        if rep.get("v4"):
            v = rep["v4"]
            lines.append(f"V4 bespaarde {v['besparing_kwh']} kWh ({v['besparing_pct']} %) t.o.v. de oude regeling "
                         f"({v['dagen']} dagen gemeten)")
        if rep.get("comfort"):
            parts = []
            for name, r in rep["comfort"].items():
                extra = []
                if r["uren_te_koud"] >= 1:
                    extra.append(f"{r['uren_te_koud']:.0f} u te koud")
                if r["uren_te_warm"] >= 1:
                    extra.append(f"{r['uren_te_warm']:.0f} u te warm")
                parts.append(f"{name} {r['gem']} °C" + (f" ({', '.join(extra)})" if extra else ""))
            lines.append("Comfort: " + "; ".join(parts))
        return title, "\n".join(lines)
