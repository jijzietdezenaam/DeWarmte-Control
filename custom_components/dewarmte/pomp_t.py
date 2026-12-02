"""V4 punt 9: COP van Pomp T leren en het slimste tapwatermoment kiezen (puur Python).

Pomp T haalt zijn warmte uit het water van de cv-kring (bron). Warmer bronwater en een koudere boiler geven een
hogere COP. PtCop leert uit elk kwartier dat Pomp T draait:

    ln COP = c0 + c1·(T_bron − 20) + c2·(T_boiler − 45)

Bronwater per uur vooruit: de geleerde gemiddelde brontemperatuur als de warmtepomp stookt (plan zegt aan),
anders die als hij stilstaat. Effectieve prijs per kWh warmte = stroomprijs / COP. De tapwaterregeling krijgt de
rang van 'nu' in die effectieve prijs i.p.v. alleen de stroomprijs: goedkope stroom mét warm bronwater wint.
"""
from __future__ import annotations

import math

PRIOR = (math.log(3.0), 0.03, -0.02)
RIDGE = (2.0, 200.0, 200.0)         # hoe sterk de schatting naar de beginwaarde trekt (minder met meer data)
KEEP = 400
SLOT_S = 900
RUN_W = 100.0
EMA = 0.02


def _solve3(a: list[list[float]], b: list[float]) -> list[float] | None:
    m = [row[:] + [bb] for row, bb in zip(a, b)]
    n = 3
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(m[r][i]))
        if abs(m[p][i]) < 1e-12:
            return None
        m[i], m[p] = m[p], m[i]
        for r in range(n):
            if r != i:
                f = m[r][i] / m[i][i]
                for c in range(i, n + 1):
                    m[r][c] -= f * m[i][c]
    return [m[i][n] / m[i][i] for i in range(n)]


class PtCop:
    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.samples: list[list[float]] = [list(x) for x in st.get("samples") or []]   # [el, th, bron, boiler]
        self.coef: list[float] = list(st.get("coef") or PRIOR)
        self.src_on: float | None = st.get("src_on")       # brontemperatuur als de warmtepomp stookt
        self.src_off: float | None = st.get("src_off")     # ... als hij stilstaat
        self._slot: dict | None = None

    def export(self) -> dict:
        return {"samples": self.samples[-KEEP:], "coef": [round(c, 5) for c in self.coef],
                "src_on": self.src_on, "src_off": self.src_off}

    # ---------------------------------------------------------------- leren
    def feed(self, now: float, el_kwh: float | None, th_kwh: float | None, pt_w: float | None,
             src: float | None, top: float | None, ao_running: bool) -> None:
        if src is not None and not (pt_w is not None and pt_w >= RUN_W):
            if ao_running:
                self.src_on = src if self.src_on is None else self.src_on + EMA * (src - self.src_on)
            else:
                self.src_off = src if self.src_off is None else self.src_off + EMA * (src - self.src_off)
        slot = int(now // SLOT_S)
        s = self._slot
        if s is not None and s["slot"] != slot:
            self._close(s, el_kwh, th_kwh)
            s = None
        if s is None:
            s = self._slot = {"slot": slot, "el0": el_kwh, "th0": th_kwh, "src": [], "top": [], "run": 0, "n": 0}
        s["n"] += 1
        if pt_w is not None and pt_w >= RUN_W:
            s["run"] += 1
            if src is not None:
                s["src"].append(src)
            if top is not None:
                s["top"].append(top)

    def _close(self, s: dict, el1: float | None, th1: float | None) -> None:
        if None in (s["el0"], s["th0"], el1, th1) or not s["src"] or not s["top"] or s["run"] < 0.8 * s["n"]:
            return
        d_el, d_th = el1 - s["el0"], th1 - s["th0"]
        if d_el < 0.05 or d_th <= 0 or not (0.8 < d_th / d_el < 8):
            return                                          # te weinig, meterreset of onzin
        self.samples.append([round(d_el, 3), round(d_th, 3), round(sum(s["src"]) / len(s["src"]), 2),
                             round(sum(s["top"]) / len(s["top"]), 2)])
        del self.samples[:-KEEP]
        self.refit()

    def refit(self) -> None:
        a = [[RIDGE[i] if i == j else 0.0 for j in range(3)] for i in range(3)]
        b = [RIDGE[i] * PRIOR[i] for i in range(3)]
        for el, th, src, top in self.samples:
            x = (1.0, src - 20.0, top - 45.0)
            y = math.log(th / el)
            for i in range(3):
                b[i] += el * x[i] * y
                for j in range(3):
                    a[i][j] += el * x[i] * x[j]
        sol = _solve3(a, b)
        if sol is not None:
            self.coef = sol

    # ---------------------------------------------------------------- voorspellen
    def cop(self, src: float, top: float) -> float:
        c0, c1, c2 = self.coef
        return max(1.0, min(7.0, math.exp(c0 + c1 * (src - 20.0) + c2 * (top - 45.0))))

    def source_for(self, heating: bool | None, fallback: float = 22.0) -> float:
        if heating and self.src_on is not None:
            return self.src_on
        if not heating and self.src_off is not None:
            return self.src_off
        return self.src_on if heating is None and self.src_on is not None else fallback

    def summary(self) -> dict:
        return {"metingen": len(self.samples),
                "cop_bron_20_boiler_45": round(self.cop(20, 45), 2), "cop_bron_30_boiler_45": round(self.cop(30, 45), 2),
                "cop_bron_20_boiler_55": round(self.cop(20, 55), 2),
                "bron_als_warmtepomp_stookt": None if self.src_on is None else round(self.src_on, 1),
                "bron_als_warmtepomp_stilstaat": None if self.src_off is None else round(self.src_off, 1)}


def effective_rank(now_price: float | None, now_src: float | None, hours: list[tuple[float | None, bool | None]],
                   pt: PtCop, top: float = 50.0) -> tuple[float | None, float | None]:
    """Rang (0 = gunstigst) van nu in prijs/COP over de komende uren, plus de COP van nu.
    hours: [(prijs, stookt de warmtepomp volgens plan)] voor het komende etmaal."""
    if now_price is None or len([h for h in hours if h[0] is not None]) < 8:
        return None, None
    cop_now = pt.cop(now_src if now_src is not None else pt.source_for(None), top)
    eff_now = now_price / cop_now if now_price >= 0 else now_price * cop_now
    effs = []
    for p, heating in hours:
        if p is None:
            continue
        c = pt.cop(pt.source_for(heating), top)
        effs.append(p / c if p >= 0 else p * c)
    return sum(1 for e in effs if e < eff_now - 1e-9) / len(effs), cop_now
