"""V4: huismodel, COP-kaart, voorspelling en plan (puur Python, geen Home Assistant-imports).

Werkwijze (geïnspireerd op o.a. Climate Advisor):
  * Elk kwartier wordt per kamer een meetpunt bewaard (temperatuur, effectieve klepstand, aanvoer,
    buiten, wind, zon) plus het warmtepompverbruik. Zo'n 14 dagen blijven bewaard.
  * Elke nacht wordt per kamer een klein natuurkundig model gefit op de laatste 7 dagen: niet op losse
    afgeleiden, maar op hoe goed het model de kamer 4 uur vooruit voorspelt (meerstaps-fout). Met een
    zachte trek naar redelijke standaardwaarden, zodat het bij weinig variatie niet ontspoort.
  * Elke nacht wordt ook eerlijk gemeten hoe goed dat is: het model van gisteren voorspelt de afgelopen
    dag (1, 4 en 12 uur vooruit), vergeleken met de simpele gok 'temperatuur blijft gelijk'.
  * De COP-kaart komt uit uurvensters met stroom- en warmtemeter, inclusief ontdooiverlies.
  * Het plan rekent 24 uur vooruit welke uren en op welke aanvoertemperatuur gestookt moet worden voor de
    minste kWh, met als harde eis: geen kamer meer dan 0,5 K onder doel, en niet langer dan een uur
    onder doel. Het plan stuurt (nog) niets aan: alleen meekijken tot het 7 dagen betrouwbaar is.

Kamermodel (per uur):
    dT/dt  = a·u·(Ts−T) − b·(T−To) − c·(T−Thuis) − km·(T−Tm) + s·zon + d
    dTm/dt = (T − Tm)/τ
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

SLOT_S = 900                                  # meetpunt per kwartier
KEEP_S = 14 * 86400
FIT_DAYS = 7
HORIZON_Q = 16                                # fit op 4 uur vooruit (in kwartieren)
PNAMES = ("a", "b", "c", "s", "d", "km", "tau")
PRIOR = (0.10, 0.04, 0.10, 0.2, 0.0, 0.10, 12.0)
SCALE = (0.10, 0.04, 0.20, 1.0, 0.5, 0.20, 24.0)
LIMITS = ((0.005, 0.8), (0.0, 0.3), (0.0, 1.0), (0.0, 3.0), (-1.0, 1.0), (0.0, 1.0), (1.0, 72.0))
REG = 0.02
LEADS_Q = (4, 16, 48)                         # 1, 4 en 12 uur
GATE_DAYS = 7
DEFICIT_MAX = 0.5                             # nooit meer dan 0,5 K onder doel
BELOW_MAX_H = 1.0                             # en niet langer dan een uur onder doel
CHARGE_K = 0.5                                # bij stoken laden kamers tot doel + 0,5
RECOVER_K_H = 0.2                             # een kamer die ver onder doel zit mag rustig terugkomen (K/u)


def _clip(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


# ----------------------------------------------------------------------------------- zon
def sun_elevation(ts: float, lat: float, lon: float) -> float:
    """Zonnehoogte in graden (benadering, ±0,5°)."""
    tt = time.gmtime(ts)
    hour = tt.tm_hour + tt.tm_min / 60 + tt.tm_sec / 3600
    g = 2 * math.pi / 365 * (tt.tm_yday - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    ha = math.radians((hour * 60 + eqt + 4 * lon) / 4 - 180)
    la = math.radians(lat)
    cz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return math.degrees(math.asin(_clip(cz, -1.0, 1.0)))


def sun_index(ts: float, lat: float, lon: float, cloud_pct: float | None) -> float:
    """0..1: hoeveel zon er op het huis staat (zonnestand × bewolking, Kasten-Czeplak)."""
    el = sun_elevation(ts, lat, lon)
    if el <= 0:
        return 0.0
    clear = math.sin(math.radians(el)) / math.sin(math.radians(61.0))     # 1 ≈ middagzon in juni (NL)
    cc = 0.5 if cloud_pct is None else _clip(cloud_pct / 100, 0.0, 1.0)
    return round(_clip(clear, 0.0, 1.0) * (1 - 0.75 * cc ** 3.4), 3)


# ----------------------------------------------------------------------------------- meetpunten
class Accumulator:
    """Middelt de waarden van één kwartier. Wordt elke regelcyclus gevoed."""

    def __init__(self) -> None:
        self.slot: int | None = None
        self.sums: dict[str, float] = {}
        self.cnt: dict[str, int] = {}

    def add(self, now: float, vals: dict[str, float | None]) -> dict | None:
        """Voeg waarden toe; geeft het afgeronde vorige kwartier terug zodra een nieuw kwartier begint."""
        slot = int(now // SLOT_S)
        done = None
        if self.slot is not None and slot != self.slot:
            done = {"t": self.slot * SLOT_S}
            for k, s in self.sums.items():
                done[k] = round(s / self.cnt[k], 4)
            self.sums, self.cnt = {}, {}
        self.slot = slot
        for k, v in vals.items():
            if v is None:
                continue
            self.sums[k] = self.sums.get(k, 0.0) + float(v)
            self.cnt[k] = self.cnt.get(k, 0) + 1
        return done


class Samples:
    """Kwartierpunten van de laatste 14 dagen."""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows: list[dict] = list(rows or [])

    def add(self, row: dict) -> None:
        if self.rows and row["t"] <= self.rows[-1]["t"]:
            return
        self.rows.append(row)
        cut = row["t"] - KEEP_S
        while self.rows and self.rows[0]["t"] < cut:
            self.rows.pop(0)

    def merge(self, rows: list[dict]) -> int:
        """Oude punten (bijv. uit de recorder) toevoegen waar nog niets is."""
        have = {r["t"] for r in self.rows}
        new = [r for r in rows if r["t"] not in have]
        self.rows = sorted(self.rows + new, key=lambda r: r["t"])
        if self.rows:
            cut = self.rows[-1]["t"] - KEEP_S
            self.rows = [r for r in self.rows if r["t"] >= cut]
        return len(new)

    def export(self) -> list[dict]:
        return self.rows

    def days(self) -> float:
        return 0.0 if len(self.rows) < 2 else (self.rows[-1]["t"] - self.rows[0]["t"]) / 86400


def house_avg(row: dict, rooms: list[str], skip: str) -> float | None:
    vals = [row.get("T_" + r) for r in rooms if r != skip and row.get("T_" + r) is not None]
    return sum(vals) / len(vals) if vals else None


# ----------------------------------------------------------------------------------- kamermodel
@dataclass
class RoomParams:
    p: list[float] = field(default_factory=lambda: list(PRIOR))
    fit_err: float | None = None
    fitted_at: float | None = None
    n: int = 0

    def export(self) -> dict:
        return {"p": [round(x, 5) for x in self.p], "fit_err": self.fit_err, "fitted_at": self.fitted_at, "n": self.n}

    @classmethod
    def load(cls, d: dict | None) -> "RoomParams":
        if not d or len(d.get("p") or []) != len(PRIOR):
            return cls()
        return cls(list(d["p"]), d.get("fit_err"), d.get("fitted_at"), int(d.get("n", 0)))

    def named(self) -> dict:
        return {n: round(v, 4) for n, v in zip(PNAMES, self.p)}


def room_rate(p: list[float], T: float, tm: float, u: float, ts: float | None, to: float, th: float,
              sun: float) -> float:
    a, b, c, s, d, km, _tau = p
    heat = a * u * ((ts if ts is not None else T) - T)     # koud water door een open radiator koelt ook
    return heat - b * (T - to) - c * (T - th) - km * (T - tm) + s * sun + d


def _penalty(p: list[float]) -> float:
    pen = 0.0
    for v, (lo, hi) in zip(p, LIMITS):
        if v < lo:
            pen += (lo - v) * 10
        elif v > hi:
            pen += (v - hi) * 10
    reg = REG * sum(((v - pr) / sc) ** 2 for v, pr, sc in zip(p, PRIOR, SCALE))
    return pen + reg


def _bounded(p: list[float]) -> list[float]:
    return [_clip(v, lo, hi) for v, (lo, hi) in zip(p, LIMITS)]


def rollout(p: list[float], rows: list[dict], i0: int, n: int, key: str, rooms: list[str],
            tm0: float | None = None) -> float | None:
    """Kamer `key` n kwartieren vooruit vanaf rows[i0], met de gemeten invoer en het gemeten huisgemiddelde."""
    T = rows[i0].get("T_" + key)
    if T is None or i0 + n >= len(rows):
        return None
    pb = _bounded(p)
    tau = pb[6]
    tm = T if tm0 is None else tm0
    alpha = 1 - math.exp(-0.25 / tau)
    for i in range(i0, i0 + n):
        r = rows[i]
        if r["t"] != rows[i0]["t"] + (i - i0) * SLOT_S:
            return None                       # gat in de data
        th = house_avg(r, rooms, key)
        to = r.get("to")
        if to is None:
            return None
        rate = room_rate(pb, T, tm, r.get("u_" + key) or 0.0, r.get("ts"), to, T if th is None else th,
                         r.get("sun") or 0.0)
        T += rate * 0.25
        tm += alpha * (T - tm)
    return T


DROP_SKIP = 0.6                               # sneller zakken dan 0,6 K per kwartier = raam/afwijking


def _odd(rows: list[dict], key: str) -> set[int]:
    """Kwartieren waarin de kamer onnatuurlijk snel afkoelt (raam open, deur naar buiten, sensor op een
    koude leiding). Daar leert en scoort het model niet op."""
    bad = set()
    prev = None
    for i, r in enumerate(rows):
        T = r.get("T_" + key)
        if T is not None and prev is not None and prev - T > DROP_SKIP:
            bad.update(range(max(0, i - 1), i + 4))
        prev = T
    return bad


def _starts(rows: list[dict], key: str, t_from: float, t_to: float, every: int, n: int) -> list[int]:
    out = []
    bad = _odd(rows, key)
    for i in range(0, max(0, len(rows) - n), every):
        r = rows[i]
        if t_from <= r["t"] < t_to and r.get("T_" + key) is not None and rows[i + n].get("T_" + key) is not None:
            if bad and any(j in bad for j in range(i, i + n + 1)):
                continue
            out.append(i)
    return out


def _tm_estimate(p: list[float], rows: list[dict], i0: int, key: str) -> float | None:
    """Massatemperatuur bij rows[i0]: exponentieel gemiddelde van de kamertemperatuur (tijdconstante τ)."""
    tau = _bounded(p)[6]
    alpha = 1 - math.exp(-0.25 / tau)
    tm = None
    for r in rows[max(0, i0 - int(tau * 8)):i0 + 1]:
        T = r.get("T_" + key)
        if T is None:
            continue
        tm = T if tm is None else tm + alpha * (T - tm)
    return tm


def fit_error(p: list[float], rows: list[dict], key: str, rooms: list[str], starts: list[int],
              n: int = HORIZON_Q, tms: dict[int, float] | None = None) -> float:
    e, cnt = 0.0, 0
    for i0 in starts:
        pred = rollout(p, rows, i0, n, key, rooms, (tms or {}).get(i0))
        act = rows[i0 + n].get("T_" + key)
        if pred is None or act is None:
            continue
        err = abs(pred - act)
        e += err if err < 1.5 else 1.5 + 0.2 * (err - 1.5)       # robuust: douche/raam telt minder zwaar
        cnt += 1
    return e / cnt if cnt else 99.0


def nelder_mead(f, x0: list[float], steps: list[float], iters: int = 300) -> tuple[list[float], float]:
    n = len(x0)
    pts = [list(x0)] + [[x0[j] + (steps[j] if j == i else 0.0) for j in range(n)] for i in range(n)]
    vals = [f(p) for p in pts]
    for _ in range(iters):
        order = sorted(range(n + 1), key=lambda i: vals[i])
        pts, vals = [pts[i] for i in order], [vals[i] for i in order]
        if abs(vals[-1] - vals[0]) < 1e-5:
            break
        c = [sum(p[j] for p in pts[:-1]) / n for j in range(n)]
        xr = [c[j] + (c[j] - pts[-1][j]) for j in range(n)]
        fr = f(xr)
        if fr < vals[0]:
            xe = [c[j] + 2 * (c[j] - pts[-1][j]) for j in range(n)]
            fe = f(xe)
            pts[-1], vals[-1] = (xe, fe) if fe < fr else (xr, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = xr, fr
        else:
            xc = [c[j] + 0.5 * (pts[-1][j] - c[j]) for j in range(n)]
            fc = f(xc)
            if fc < vals[-1]:
                pts[-1], vals[-1] = xc, fc
            else:
                pts = [pts[0]] + [[pts[0][j] + 0.5 * (p[j] - pts[0][j]) for j in range(n)] for p in pts[1:]]
                vals = [vals[0]] + [f(p) for p in pts[1:]]
    i = min(range(n + 1), key=lambda i: vals[i])
    return pts[i], vals[i]


def fit_room(rows: list[dict], key: str, rooms: list[str], prev: RoomParams, t_end: float,
             days: float = FIT_DAYS) -> RoomParams:
    """Fit op de `days` dagen vóór t_end (meerstaps-fout 4 u, starts elk half uur)."""
    starts = _starts(rows, key, t_end - days * 86400, t_end - HORIZON_Q * SLOT_S, 2, HORIZON_Q)
    if len(starts) < 48:                      # minder dan een dag bruikbare data: niet fitten
        return prev
    cache: dict[float, dict[int, float]] = {}

    def tms_for(p):
        tau = round(_bounded(p)[6], 1)
        if tau not in cache:
            cache[tau] = {i: _tm_estimate(p, rows, i, key) for i in starts}
        return cache[tau]

    def f(p):
        return fit_error(p, rows, key, rooms, starts, tms=tms_for(p)) + _penalty(p)

    best, val = None, 1e9
    for x0 in (prev.p, list(PRIOR)):
        x, v = nelder_mead(f, list(x0), [s * 0.5 for s in SCALE], 300)
        if v < val:
            best, val = x, v
    best = _bounded(best)
    return RoomParams(best, round(fit_error(best, rows, key, rooms, starts, tms=tms_for(best)), 3),
                      t_end, len(starts))


def score_window(params: dict[str, RoomParams], rows: list[dict], rooms: list[str], t_from: float,
                 t_to: float) -> dict:
    """Eerlijke score: voorspel elk uur in [t_from, t_to) 1, 4 en 12 uur vooruit met gemeten invoer.
    Vergelijk met 'blijft gelijk'. Geeft per vooruitkijktijd de gemiddelde |fout| (K) van beide."""
    out: dict = {}
    for n in LEADS_Q:
        me, pe, cnt = 0.0, 0.0, 0
        per_room = {}
        for key in rooms:
            if key not in params:
                continue
            rme, rpe, rc = 0.0, 0.0, 0
            for i0 in _starts(rows, key, t_from, t_to, 4, n):
                tm = _tm_estimate(params[key].p, rows, i0, key)
                pred = rollout(params[key].p, rows, i0, n, key, rooms, tm)
                if pred is None:
                    continue
                act = rows[i0 + n]["T_" + key]
                rme += abs(pred - act)
                rpe += abs(rows[i0]["T_" + key] - act)
                rc += 1
            if rc:
                per_room[key] = {"model": round(rme / rc, 2), "blijft_gelijk": round(rpe / rc, 2)}
                me, pe, cnt = me + rme, pe + rpe, cnt + rc
        if cnt:
            out[f"{n // 4}u"] = {"model": round(me / cnt, 3), "blijft_gelijk": round(pe / cnt, 3), "n": cnt,
                                 "kamers": per_room}
    return out


# ----------------------------------------------------------------------------------- afgifte (kW)
def fit_emitters(rows: list[dict], rooms: list[str], prev: dict[str, float] | None = None) -> dict[str, float]:
    """Warmtemeter (kW) ≈ Σ A_k·u_k·(Ts−T_k): hoeveel kW elke radiator per K overtemperatuur levert.
    Niet-negatieve kleinste kwadraten (coördinaatafdaling), alleen kwartieren zonder ontdooien/tapwater."""
    X, Y = [], []
    for r in rows:
        if r.get("q") is None or r.get("ts") is None or (r.get("defrost") or 0) > 0.1 or (r.get("dhw") or 0) > 0.1:
            continue
        x = []
        for k in rooms:
            T = r.get("T_" + k)
            x.append(0.0 if T is None else (r.get("u_" + k) or 0.0) * max(0.0, r["ts"] - T))
        if sum(x) <= 0.5:
            continue
        X.append(x)
        Y.append(r["q"])
    A = [max(0.0, (prev or {}).get(k, 0.03)) for k in rooms]
    if len(Y) < 48:
        return {k: round(a, 4) for k, a in zip(rooms, A)}
    # zachte trek naar 'alle radiatoren gelijk' (anders verdeelt het de warmte willekeurig over kamers
    # waarvan de kleppen steeds tegelijk open staan)
    share = sum(Y) / max(1e-6, sum(sum(x) for x in X))
    dens = [sum(x[j] * x[j] for x in X) for j in range(len(rooms))]
    lam = 0.3 * (sum(dens) / len(dens))
    for _ in range(60):
        for j in range(len(rooms)):
            num = lam * share
            den = lam
            for x, y in zip(X, Y):
                if x[j] == 0:
                    continue
                rest = y - sum(A[i] * x[i] for i in range(len(rooms)) if i != j)
                num += x[j] * rest
                den += x[j] * x[j]
            A[j] = max(0.0, num / den)
    return {k: round(a, 4) for k, a in zip(rooms, A)}


# ----------------------------------------------------------------------------------- COP-kaart
COP_PRIOR = (math.log(3.7), -0.035, 0.035, 0.08)     # ln COP = c0 + c1·(Ts−30) + c2·To + c3·stil


class CopMap:
    """Uurvensters met stroom en warmte per (buiten, aanvoer, stil/normaal), plus een gladde fit."""

    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.bins: dict[str, list[float]] = {k: list(v) for k, v in (st.get("bins") or {}).items()}
        self.coef: list[float] = list(st.get("coef") or COP_PRIOR)
        self.hour: dict = st.get("hour") or {}

    def export(self) -> dict:
        return {"bins": {k: [round(x, 3) for x in v] for k, v in self.bins.items()},
                "coef": [round(x, 5) for x in self.coef], "hour": self.hour}

    @staticmethod
    def key(to: float, ts: float, silent: bool) -> str:
        return f"{int(math.floor(to / 2) * 2)}|{int(math.floor(ts / 2) * 2)}|{'stil' if silent else 'normaal'}"

    def add_slot(self, r: dict) -> None:
        """Kwartierpunt verwerken; per vol uur één venster in de kaart (alleen als de compressor het hele
        uur voor verwarming draaide, ontdooien telt mee als verlies)."""
        hour = int(r["t"] // 3600)
        h = self.hour
        if h.get("h") != hour:
            if h.get("n") == 4 and h.get("ok") and h.get("el", 0) > 0.05:
                k = self.key(h["to"] / 4, h["ts"] / 4, h["sil"] >= 2)
                b = self.bins.setdefault(k, [0.0, 0.0, 0.0])
                b[0] += h["el"]
                b[1] += h["th"]
                b[2] += 1
            self.hour = h = {"h": hour, "n": 0, "ok": True, "el": 0.0, "th": 0.0, "to": 0.0, "ts": 0.0, "sil": 0}
        if r.get("p") is None or r.get("q") is None or r.get("to") is None or r.get("ts") is None:
            h["ok"] = False
            return
        if (r.get("f") or 0) <= 0 or (r.get("dhw") or 0) > 0:
            h["ok"] = False
        h["n"] += 1
        h["el"] += r["p"] / 1000 * 0.25
        h["th"] += r["q"] * 0.25
        h["to"] += r["to"]
        h["ts"] += r["ts"]
        h["sil"] += 1 if (r.get("silent") or 0) > 0.5 else 0

    def refit(self) -> None:
        """Gewogen kleinste kwadraten op ln COP, met de vorige waarden als zachte trek."""
        rows = []
        for k, (el, th, n) in self.bins.items():
            if el <= 0 or th <= 0:
                continue
            to, ts, mode = k.split("|")
            rows.append(([1.0, float(ts) + 1 - 30, float(to) + 1, 1.0 if mode == "stil" else 0.0],
                         math.log(th / el), el))
        lam = [4.0, 4.0, 4.0, 4.0]            # zachte trek naar de standaard (gewicht ~4 kWh)
        n = 4
        A = [[lam[i] if i == j else 0.0 for j in range(n)] for i in range(n)]
        b = [lam[i] * COP_PRIOR[i] for i in range(n)]
        for x, y, w in rows:
            for i in range(n):
                b[i] += w * x[i] * y
                for j in range(n):
                    A[i][j] += w * x[i] * x[j]
        self.coef = _solve(A, b) or list(COP_PRIOR)

    def cop(self, to: float, ts: float, silent: bool = True) -> float:
        c0, c1, c2, c3 = self.coef
        return _clip(math.exp(c0 + c1 * (ts - 30) + c2 * to + c3 * (1 if silent else 0)), 1.5, 7.0)

    def table(self) -> list[dict]:
        out = []
        for k, (el, th, n) in sorted(self.bins.items(), key=lambda kv: kv[0]):
            to, ts, mode = k.split("|")
            if el > 0:
                out.append({"buiten": int(to), "aanvoer": int(ts), "modus": mode, "uren": int(n),
                            "cop": round(th / el, 2)})
        return out


def _solve(A: list[list[float]], b: list[float]) -> list[float] | None:
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-12:
            return None
        M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                for k in range(c, n + 1):
                    M[r][k] -= f * M[c][k]
    return [M[i][n] / M[i][i] for i in range(n)]


# ----------------------------------------------------------------------------------- weersverwachting
class ForecastTracker:
    """Onthoudt per uur de verwachting en meet hoe ver Met.no gemiddeld naast je eigen buitensensor zit."""

    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.pending: dict[str, float] = st.get("pending") or {}     # "uur|lead" -> verwachte temp
        self.bias: dict[str, float] = st.get("bias") or {}
        self.mae: dict[str, float] = st.get("mae") or {}

    def export(self) -> dict:
        return {"pending": self.pending, "bias": self.bias, "mae": self.mae}

    @staticmethod
    def bucket(lead_h: float) -> str:
        return "0-6" if lead_h < 6 else "6-12" if lead_h < 12 else "12-24" if lead_h < 24 else "24-48"

    def record(self, now: float, hours: list[dict]) -> None:
        h_now = int(now // 3600)
        for row in hours:
            h = int(row["t"] // 3600)
            lead = h - h_now
            if 1 <= lead <= 48 and lead in (1, 3, 6, 12, 24, 36) and row.get("to") is not None:
                self.pending[f"{h}|{lead}"] = row["to"]
        if len(self.pending) > 600:
            for k in sorted(self.pending)[:-600]:
                del self.pending[k]

    def observe(self, now: float, measured: float | None) -> None:
        if measured is None:
            return
        h_now = int(now // 3600)
        for k in [k for k in self.pending if int(k.split("|")[0]) <= h_now]:
            h, lead = (int(x) for x in k.split("|"))
            if h == h_now:
                b = self.bucket(lead)
                err = measured - self.pending[k]
                self.bias[b] = round(self.bias.get(b, 0.0) + 0.05 * (err - self.bias.get(b, 0.0)), 3)
                self.mae[b] = round(self.mae.get(b, 1.0) + 0.05 * (abs(err) - self.mae.get(b, 1.0)), 3)
            del self.pending[k]

    def corrected(self, to: float, lead_h: float) -> float:
        return to + self.bias.get(self.bucket(lead_h), 0.0)


# ----------------------------------------------------------------------------------- plan
CHARGE_HIGH = 1.0                             # in warme uren mogen kamers tot doel + 1 laden (buffer)
OBJ_KWH, OBJ_EUR, OBJ_EUR_KWH = "kwh", "eur", "eur_kwh"
OBJECTIVES = {OBJ_KWH: "zo min mogelijk kWh", OBJ_EUR: "zo goedkoop mogelijk",
              OBJ_EUR_KWH: "goedkoopst, bij weinig verschil de zuinigste"}
TIE_KWH = 0.03                                # eur_kwh: elke kWh telt 3 % van de gemiddelde prijs extra mee


@dataclass
class PlanInput:
    now: float
    rooms: list[str]
    names: dict[str, str]
    temps: dict[str, float | None]
    tms: dict[str, float | None]
    params: dict[str, RoomParams]
    emitters: dict[str, float]
    targets: list[dict[str, float | None]]    # per uur, per kamer
    hours: list[dict]                         # per uur: t, to, wind, sun
    curve: list[float]                        # stooklijn+offset per uur (huidige regeling)
    min_supply: float = 25.0
    max_supply: float = 40.0
    silent: bool = True
    caps: dict[str, float] = field(default_factory=dict)    # maximale kamertemperatuur (bijv. slaapkamers 19)
    soft: set[str] = field(default_factory=set)             # kamers met een minder betrouwbare sensor (TRV-sensor)
    above_curve: float = 2.0                                # aanvoer nooit meer dan zoveel boven de stooklijn
    prices: list[float | None] = field(default_factory=list)    # €/kWh per uur (Tibber, incl. belasting)
    co2: list[float | None] = field(default_factory=list)       # g CO₂/kWh per uur (schatting, alleen tonen)
    objective: str = "eur_kwh"                              # waarop het plan stuurt
    block_price: float | None = None                        # vanaf deze prijs niet stoken (tenzij kamer < block_floor)
    block_floor: float = 16.0


@dataclass
class SimResult:
    kwh_el: float
    kwh_th: float
    viol: float
    temps: dict[str, list[float]]
    heat_h: list[float]
    el_h: list[float]
    worst: dict[str, float]
    eur: float | None = None
    co2_kg: float | None = None


def _money(pi: "PlanInput", el_h: list[float]) -> tuple[float | None, float | None]:
    eur = co2 = None
    if len(pi.prices) >= len(el_h) and all(p is not None for p in pi.prices[:len(el_h)]):
        eur = round(sum(e * p for e, p in zip(el_h, pi.prices)), 3)
    if len(pi.co2) >= len(el_h) and all(c is not None for c in pi.co2[:len(el_h)]):
        co2 = round(sum(e * c for e, c in zip(el_h, pi.co2)) / 1000, 2)
    return eur, co2


def _priced(pi: "PlanInput") -> bool:
    return bool(pi.prices) and len(pi.prices) >= len(pi.hours) and all(p is not None for p in pi.prices[:len(pi.hours)])


def objective_value(pi: "PlanInput", r: "SimResult") -> float:
    """Waarde die het plan minimaliseert (zonder comfortstraf). Zonder prijzen altijd kWh."""
    if pi.objective == OBJ_KWH or r.eur is None:
        return r.kwh_el
    if pi.objective == OBJ_EUR:
        return r.eur
    avg = sum(pi.prices[:len(pi.hours)]) / len(pi.hours)
    return r.eur + TIE_KWH * avg * r.kwh_el


def simulate_plan(pi: PlanInput, cop: CopMap, supply: list[float | None], baseline: bool = False,
                  charge: list[float] | None = None) -> SimResult:
    """Simuleer 24 uur met per uur een aanvoertemperatuur (None = uit) en een laadniveau.

    Kleppen: open zolang de kamer onder doel + laadniveau zit (0,5 normaal, 1,0 = bufferen in een warm uur),
    nooit boven het kamermaximum. baseline=True bootst de huidige regeling na: pomp aan zodra een kamer 0,5
    onder doel is, uit als alle kamers doel + 0,5 halen; aanvoer = stooklijn."""
    keys = [k for k in pi.rooms if pi.temps.get(k) is not None and k in pi.params]
    T = {k: pi.temps[k] for k in keys}
    tm = {k: pi.tms.get(k) if pi.tms.get(k) is not None else T[k] for k in keys}
    P = {k: _bounded(pi.params[k].p) for k in keys}
    out = {k: [] for k in keys}
    below = {k: 0.0 for k in keys}
    worst = {k: 0.0 for k in keys}
    # wie nu al ver onder doel zit (bijv. net thuisgekomen) mag rustig terugkomen (RECOVER_K_H); langzamer
    # opwarmen is goedkoper dan met hoge aanvoer forceren
    tg0 = pi.targets[0] if pi.targets else {}
    init = {k: max(0.0, (tg0.get(k) or T[k]) - T[k]) for k in keys}
    elapsed = 0.0
    kwh_el = kwh_th = viol = 0.0
    heat_h, el_h = [], []
    on = False
    sub = 12
    h = 1.0 / sub
    for j, hr in enumerate(pi.hours):
        to, sun = hr["to"], hr.get("sun", 0.0)
        tg = pi.targets[j] if j < len(pi.targets) else pi.targets[-1]
        ch = CHARGE_K if baseline or charge is None else charge[j]
        q_hour = el_hour = 0.0
        for _ in range(sub):
            if baseline:
                deficits = [tg[k] - T[k] for k in keys if tg.get(k) is not None]
                if not on and deficits and max(deficits) >= 0.45:
                    on = True
                elif on and deficits and max(deficits) <= -0.45:
                    on = False
                ts = pi.curve[j] if on else None
            else:
                ts = supply[j]
            pr = pi.prices[j] if j < len(pi.prices) else None
            if ts is not None and pi.block_price and pr is not None and pr >= pi.block_price \
                    and not any(T[k] < pi.block_floor for k in keys):
                ts = None                                   # dure stroom: niet stoken (zoals de regeling)
            mean = sum(T.values()) / len(T) if T else 0.0
            q = 0.0
            new = {}
            for k in keys:
                p = P[k]
                target = tg.get(k)
                u = 0.0
                if ts is not None and target is not None:
                    top = target + ch
                    if k in pi.caps:
                        top = min(top, max(target, pi.caps[k]))
                    if T[k] < top:
                        u = 1.0
                th = (mean * len(T) - T[k]) / (len(T) - 1) if len(T) > 1 else T[k]
                rate = room_rate(p, T[k], tm[k], u, ts, to, th, sun)
                if ts is not None:
                    q += pi.emitters.get(k, 0.03) * u * max(0.0, ts - T[k])
                T2 = T[k] + rate * h
                new[k] = (T2, tm[k] + (1 - math.exp(-h / p[6])) * (T2 - tm[k]))
            elapsed += h
            for k in keys:
                T[k], tm[k] = new[k]
                target = tg.get(k)
                if target is not None:
                    d = target - T[k]
                    worst[k] = max(worst[k], d)
                    allowed = max(DEFICIT_MAX, init[k] - RECOVER_K_H * elapsed)
                    below[k] = below[k] + h if d > 0.05 else 0.0
                    wgt = 0.2 if k in pi.soft else 1.0
                    if d > allowed:
                        viol += (d - allowed) * h * 10 * wgt
                    if below[k] > max(BELOW_MAX_H, init[k] / RECOVER_K_H + BELOW_MAX_H):
                        viol += h * 2 * wgt
            if ts is not None and q > 0:
                c = cop.cop(to, ts, pi.silent)
                q_hour += q * h
                el_hour += q / c * h
        for k in keys:
            out[k].append(round(T[k], 2))
        heat_h.append(round(q_hour, 3))
        el_h.append(round(el_hour, 3))
        kwh_th += q_hour
        kwh_el += el_hour
    eur, co2 = _money(pi, el_h)
    return SimResult(round(kwh_el, 3), round(kwh_th, 3), round(viol, 3), out, heat_h, el_h,
                     {k: round(v, 2) for k, v in worst.items()}, eur, co2)


def make_plan(pi: PlanInput, cop: CopMap, passes: int = 3, budget_s: float = 25.0) -> dict:
    """Zoek per uur de aanvoertemperatuur (of uit) en het laadniveau die het doel (kWh of euro's) het laagst
    maken en de comforteisen halen.

    1. Per uur: uit / lager / hoger / stooklijn, en laden tot doel + 0,5 of + 1.
    2. Verschuiven: een duur uur (koud = lage COP, of hoge prijs) uitzetten en eerder meer laden.
    De zoektocht start vanuit een paar verschillende beginplannen en houdt het beste; zo blijft hij minder
    snel steken in een plan dat alleen lokaal goed is."""
    n = len(pi.hours)
    t_start = time.monotonic()
    base = simulate_plan(pi, cop, [None] * n, baseline=True)
    money = pi.objective != OBJ_KWH and _priced(pi)
    unit = max(0.05, sum(pi.prices[:n]) / n) if money else 1.0       # comfortstraf in de eenheid van het doel

    def cost(sp, ch):
        r = simulate_plan(pi, cop, sp, charge=ch)
        return objective_value(pi, r) + 100 * unit * r.viol, r

    def top(j):
        return min(pi.max_supply, pi.curve[j] + pi.above_curve)

    def dear(k):                              # hoe 'duur' is stoken in uur k (lagere COP en/of hogere prijs)
        c = cop.cop(pi.hours[k]["to"], pi.curve[k], pi.silent)
        return (pi.prices[k] if money else 1.0) / c

    def search(supply, charge, budget):
        t0 = time.monotonic()
        best_c, best_r = cost(supply, charge)

        def opts_for(j):
            cur = supply[j]
            centre = cur if cur is not None else pi.curve[j]
            out = [(None, CHARGE_K)]
            for d in (-4, -2, -1, 0, 1, 2, 4):
                ts = _clip(round(centre + d), pi.min_supply, top(j))
                for ch in (CHARGE_K, CHARGE_HIGH):
                    out.append((ts, ch))
            out.append((_clip(round(pi.curve[j]), pi.min_supply, top(j)), CHARGE_K))
            return list(dict.fromkeys(out))

        for _ in range(passes):
            improved = False
            for j in range(n):
                if time.monotonic() - t0 > budget:
                    break
                for ts, ch in opts_for(j):
                    if (ts, ch) == (supply[j], charge[j]):
                        continue
                    sp, cg = supply[:], charge[:]
                    sp[j], cg[j] = ts, ch
                    c, r = cost(sp, cg)
                    if c < best_c - 1e-4:
                        supply, charge, best_c, best_r, improved = sp, cg, c, r, True
            order = sorted((k for k in range(n) if supply[k] is not None), key=dear, reverse=True)
            for k in order:
                if time.monotonic() - t0 > budget:
                    break
                for j in range(max(0, k - 12), k):
                    if dear(j) >= dear(k) * 0.97:
                        continue
                    ts_j = supply[j] if supply[j] is not None else _clip(round(pi.curve[j]), pi.min_supply, top(j))
                    for extra in (0, 1, 2):
                        sp, cg = supply[:], charge[:]
                        sp[k], cg[k] = None, CHARGE_K
                        sp[j], cg[j] = _clip(ts_j + extra, pi.min_supply, top(j)), CHARGE_HIGH
                        c, r = cost(sp, cg)
                        if c < best_c - 1e-4:
                            supply, charge, best_c, best_r, improved = sp, cg, c, r, True
                            break
                    if supply[k] is None:
                        break
            if not improved:
                break
        return best_c, supply, charge, best_r

    starts = [
        ([round(pi.curve[j] * 2) / 2 if base.heat_h[j] > 0 else None for j in range(n)], [CHARGE_K] * n),
        ([_clip(round(pi.curve[j]) - 2, pi.min_supply, top(j)) for j in range(n)], [CHARGE_K] * n),
    ]
    if money:                                 # goedkope uren vol laden, dure uren uit
        cheap = sorted(pi.prices[:n])[n // 2]
        starts.append(([_clip(round(pi.curve[j]), pi.min_supply, top(j)) if pi.prices[j] <= cheap else None
                        for j in range(n)], [CHARGE_HIGH if pi.prices[j] <= cheap else CHARGE_K for j in range(n)]))
    best = None
    for k, (sp, cg) in enumerate(starts):
        left = budget_s - (time.monotonic() - t_start)
        if left <= 0:
            break
        res = search(sp, cg, left / (len(starts) - k))
        if best is None or res[0] < best[0] - 1e-6:
            best = res
    _c, supply, charge, best_r = best
    return {"supply": supply, "charge": charge, "plan": best_r, "base": base}


def explain(pi: PlanInput, res: dict, cop: CopMap) -> str:
    plan, base, supply = res["plan"], res["base"], res["supply"]
    charge = res.get("charge") or [CHARGE_K] * len(supply)
    on = [j for j, s in enumerate(supply) if s is not None and plan.heat_h[j] > 0]
    if not on:
        txt = "Komende 24 uur hoeft de pomp volgens het model niet te stoken."
    else:
        blocks, start = [], on[0]
        for prev, cur in zip(on, on[1:] + [None]):
            if cur is None or cur != prev + 1:
                blocks.append((start, prev))
                start = cur
        parts = []
        for s, e in blocks[:4]:
            t0 = time.strftime("%H:%M", time.localtime(pi.hours[s]["t"]))
            t1 = time.strftime("%H:%M", time.localtime(pi.hours[e]["t"] + 3600))
            ts = [supply[j] for j in range(s, e + 1)]
            to = sum(pi.hours[j]["to"] for j in range(s, e + 1)) / (e - s + 1)
            rng = f"{min(ts):.0f}" if round(min(ts)) == round(max(ts)) else f"{min(ts):.0f}–{max(ts):.0f}"
            when = "de hele dag" if e - s + 1 >= len(pi.hours) else f"{t0}–{t1}"
            buf = " en buffert" if any(charge[j] > CHARGE_K for j in range(s, e + 1)) else ""
            parts.append(f"{when} op {rng} °C{buf} (buiten {to:.0f} °C)")
        if len(blocks) > 4:
            parts.append(f"en nog {len(blocks) - 4} korte blokken")
        txt = "Stookt " + ", ".join(parts) + "."
    if base.kwh_el > 0:
        diff = base.kwh_el - plan.kwh_el
        pct = diff / base.kwh_el * 100
        txt += (f" Verwacht {plan.kwh_el:.1f} kWh tegen {base.kwh_el:.1f} kWh met de huidige regeling"
                f" ({'−' if diff >= 0 else '+'}{abs(pct):.0f} %)")
        if plan.eur is not None and base.eur is not None:
            txt += f", € {plan.eur:.2f} tegen € {base.eur:.2f}".replace(".", ",")
        txt += "."
    if base.viol > plan.viol + 0.5 and plan.kwh_el > base.kwh_el:
        txt += " De huidige regeling zou kamers te ver laten zakken; daarom stookt het plan meer."
    if plan.viol > 0:
        txt += " Let op: niet alle kamers halen het minimum volgens het model."
    return txt


def replay_day(rows: list[dict], rooms: list[str], params: dict[str, RoomParams], emitters: dict[str, float],
               cop: CopMap, t_from: float, t_to: float) -> dict | None:
    """Terugkijken op een etmaal: gemeten verbruik tegen wat de huidige regeling volgens het model had gebruikt
    bij hetzelfde weer en dezelfde doelen. Zo wordt de besparing van het plan gemeten, niet alleen voorspeld."""
    sel = [r for r in rows if t_from <= r["t"] < t_to]
    if len(sel) < 80:
        return None
    hours, targets, curve = [], [], []
    for h0 in range(int(t_from), int(t_to), 3600):
        hs = [r for r in sel if h0 <= r["t"] < h0 + 3600]
        if not hs:
            return None
        hours.append({"t": h0, "to": sum(r.get("to") or 0 for r in hs) / len(hs),
                      "sun": sum(r.get("sun") or 0 for r in hs) / len(hs)})
        tg = {}
        for k in rooms:
            g = [r["G_" + k] for r in hs if r.get("G_" + k) is not None]
            tg[k] = sum(g) / len(g) if g else None
        targets.append(tg)
        cv = [r["curve"] for r in hs if r.get("curve") is not None]
        curve.append(sum(cv) / len(cv) if cv else 34 - 0.5 * hours[-1]["to"])
    if any(all(v is None for v in tg.values()) for tg in targets):
        return None
    i0 = rows.index(sel[0])
    temps = {k: sel[0].get("T_" + k) for k in rooms}
    tms = {k: _tm_estimate(params[k].p, rows, i0, k) if k in params else None for k in rooms}
    pi = PlanInput(now=t_from, rooms=rooms, names={k: k for k in rooms}, temps=temps, tms=tms, params=params,
                   emitters=emitters, targets=targets, hours=hours, curve=curve)
    base = simulate_plan(pi, cop, [None] * len(hours), baseline=True)
    heat = [r for r in sel if not (r.get("dhw") or 0) > 0.1]
    measured = sum((r.get("p") or 0) for r in heat) / 1000 * 0.25
    steer_h = sum((r.get("steer") or 0) for r in sel) * 0.25
    below = {}
    for k in rooms:
        d = [max(0.0, (r.get("G_" + k) or 0) - (r.get("T_" + k) or 0)) for r in sel
             if r.get("G_" + k) is not None and r.get("T_" + k) is not None]
        if d:
            below[k] = round(max(d), 2)
    return {"kwh_gemeten": round(measured, 2), "kwh_huidige_regeling_model": base.kwh_el,
            "uren_gestuurd": round(steer_h, 1), "buiten_gem": round(sum(h["to"] for h in hours) / len(hours), 1),
            "max_tekort": below}


PREHEAT_OK_K = 0.3                            # opgewarmd = hooguit 0,3 K onder het thuisdoel


def preheat_hours(params: dict[str, "RoomParams"], temps: dict[str, float | None], tms: dict[str, float | None],
                  targets: dict[str, float | None], to: float, ts: float, max_h: float = 6.0,
                  step_h: float = 1 / 12) -> float | None:
    """Hoeveel uur stoken (alle kleppen open, aanvoer ts) tot elke kamer met een hoger thuisdoel op dat doel is.

    Kamers zonder geleerd model, al warm genoeg, of die het binnen max_h niet halen (slecht model of te zwakke
    radiator) tellen niet mee: daarop wachten zou alleen de rest veel te vroeg laten opwarmen.
    Geeft None als er niets te rekenen valt."""
    keys = [k for k, t in targets.items() if t is not None and temps.get(k) is not None
            and params.get(k) is not None and params[k].fitted_at]
    if not keys:
        return None
    T = {k: float(temps[k]) for k in keys}
    tm = {k: float(tms.get(k) if tms.get(k) is not None else temps[k]) for k in keys}
    need = {k for k in keys if T[k] < targets[k] - PREHEAT_OK_K}
    if not need:
        return 0.0
    done: dict[str, float] = {}
    t = 0.0
    while t < max_h and len(done) < len(need):
        mean = sum(T.values()) / len(T)
        new = {}
        for k in keys:
            p = params[k].p
            th = (mean * len(T) - T[k]) / (len(T) - 1) if len(T) > 1 else T[k]
            u = 1.0 if T[k] < targets[k] else 0.0
            T2 = T[k] + room_rate(p, T[k], tm[k], u, ts, to, th, 0.0) * step_h
            new[k] = (T2, tm[k] + (1 - math.exp(-step_h / max(p[6], 0.5))) * (T2 - tm[k]))
        t += step_h
        for k in keys:
            T[k], tm[k] = new[k]
            if k in need and k not in done and T[k] >= targets[k] - PREHEAT_OK_K:
                done[k] = t
    return max(done.values()) if done else None
