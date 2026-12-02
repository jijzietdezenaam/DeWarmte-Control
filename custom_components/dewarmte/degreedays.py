"""V4 punt 10: kWh per graaddag (puur Python, geen Home Assistant-imports).

Graaddagen: basis 18 °C, gewogen zoals in Nederland gebruikelijk (nov–feb × 1,1; mrt en okt × 1,0;
apr–sep × 0,8). Verbruik: alleen ruimteverwarming, dus stroom van de warmtepomp zonder de momenten dat hij
alleen bijspringt voor Pomp T (bronondersteuning).

Per dag: gewogen graaddagen, kWh stroom, kWh warmte, gemiddelde buitentemperatuur. Daaruit:
  * trend: kWh/graaddag per week en maand, en dit stookseizoen;
  * aanpassingen: je noteert een aanpassing (bijv. 'kelderplafond geïsoleerd'); vergelijking 28 dagen ervoor/erna;
  * melding: afgelopen 7 dagen > 25 % slechter dan de 28 dagen daarvoor;
  * voorspelling: verwachte kWh en kosten voor de rest van het stookseizoen (tot en met mei), met normale
    graaddagen van De Bilt (benadering).
"""
from __future__ import annotations

import time

BASE = 18.0
KEEP_DAYS = 400
MIN_GD = 2.0                   # dagen met minder graaddagen zeggen weinig (zon, tapwater, ruis)
WORSE = 1.25
# normale ongewogen graaddagen per maand (basis 18 °C, De Bilt, benadering)
NORMAL = {1: 455, 2: 405, 3: 365, 4: 260, 5: 150, 6: 70, 7: 35, 8: 35, 9: 90, 10: 220, 11: 340, 12: 430}


def weight(month: int) -> float:
    if month in (11, 12, 1, 2):
        return 1.1
    if month in (3, 10):
        return 1.0
    return 0.8


def gd(mean_to: float, month: int) -> float:
    return max(0.0, BASE - mean_to) * weight(month)


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


class DegreeDays:
    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.days: dict[str, dict] = {k: dict(v) for k, v in (st.get("days") or {}).items()}
        self.marks: list[list[str]] = [list(m) for m in st.get("marks") or []]
        self._cur: dict | None = st.get("cur")

    def export(self) -> dict:
        return {"days": self.days, "marks": self.marks, "cur": self._cur}

    # ---------------------------------------------------------------- invoer
    def feed(self, now: float, to: float | None, el_kwh: float | None, th_kwh: float | None,
             support: bool, pt_kwh: float | None = None, price: float | None = None) -> None:
        """Elke regelcyclus: buitentemperatuur, meterstanden (kWh, oplopend) en of er bronondersteuning is."""
        day = _day(now)
        c = self._cur
        if c is not None and c["d"] != day:
            self._close(c)
            c = None
        if c is None:
            c = self._cur = {"d": day, "to_sum": 0.0, "to_n": 0, "el": 0.0, "th": 0.0, "last_el": el_kwh,
                             "last_th": th_kwh, "sup_el": 0.0, "t0": now, "pt": 0.0, "last_pt": pt_kwh, "eur": 0.0}
        if to is not None:
            c["to_sum"] += to
            c["to_n"] += 1
        if el_kwh is not None:
            if c["last_el"] is not None and 0 <= el_kwh - c["last_el"] < 5:
                d = el_kwh - c["last_el"]
                c["el"] += d
                if price is not None:
                    c["eur"] = c.get("eur", 0.0) + d * price
                if support:
                    c["sup_el"] += d
            c["last_el"] = el_kwh
        if pt_kwh is not None:
            last = c.get("last_pt")
            if last is not None and 0 <= pt_kwh - last < 5:
                c["pt"] = c.get("pt", 0.0) + pt_kwh - last
                if price is not None:
                    c["eur"] = c.get("eur", 0.0) + (pt_kwh - last) * price
            c["last_pt"] = pt_kwh
        if th_kwh is not None:
            if c["last_th"] is not None and 0 <= th_kwh - c["last_th"] < 30:
                c["th"] += th_kwh - c["last_th"]
            c["last_th"] = th_kwh

    def _close(self, c: dict) -> None:
        if c["to_n"] < 50:                              # te weinig metingen die dag (herstart, storing)
            return
        to = c["to_sum"] / c["to_n"]
        month = int(c["d"][5:7])
        self.days[c["d"]] = {"gd": round(gd(to, month), 2), "kwh": round(max(0.0, c["el"] - c["sup_el"]), 2),
                             "th": round(c["th"], 2), "to": round(to, 1),
                             "pt_kwh": round(c.get("pt", 0.0) + c["sup_el"], 2), "eur": round(c.get("eur", 0.0), 2)}
        self._trim()

    def add_day(self, day: str, mean_to: float, kwh: float, th: float | None = None) -> None:
        """Uit de geschiedenis (recorder): alleen dagen die nog niet bekend zijn."""
        if day in self.days:
            return
        self.days[day] = {"gd": round(gd(mean_to, int(day[5:7])), 2), "kwh": round(max(0.0, kwh), 2),
                          "th": None if th is None else round(th, 2), "to": round(mean_to, 1), "hist": True}
        self._trim()

    def _trim(self) -> None:
        for old in sorted(self.days)[:-KEEP_DAYS]:
            del self.days[old]

    def mark(self, now: float, text: str) -> None:
        text = (text or "").strip()[:100]
        if text:
            self.marks.append([_day(now), text])
            del self.marks[:-30]

    # ---------------------------------------------------------------- uitkomsten
    def _range(self, a: str, b: str) -> list[dict]:
        return [v for d, v in self.days.items() if a <= d < b]

    @staticmethod
    def ratio(days: list[dict]) -> tuple[float | None, int]:
        use = [x for x in days if x["gd"] >= MIN_GD]
        g = sum(x["gd"] for x in use)
        if len(use) < 3 or g <= 0:
            return None, len(use)
        return sum(x["kwh"] for x in use) / g, len(use)

    def window(self, now: float, back_from: int, back_to: int) -> tuple[float | None, int]:
        """kWh/graaddag over de dagen [now - back_from, now - back_to)."""
        return self.ratio(self._range(_day(now - back_from * 86400), _day(now - back_to * 86400)))

    def season_start(self, now: float) -> str:
        lt = time.localtime(now)
        y = lt.tm_year if lt.tm_mon >= 9 else lt.tm_year - 1
        return f"{y}-09-01"

    def forecast(self, now: float, price: float | None) -> dict | None:
        """Verwachte kWh (en kosten) van vandaag tot en met mei, met het eigen kWh/graaddag van de laatste 28 dagen."""
        r, _n = self.window(now, 28, 0)
        if r is None:
            r, _n = self.ratio(self._range(self.season_start(now), _day(now + 86400)))
        if r is None:
            return None
        lt = time.localtime(now)
        if 6 <= lt.tm_mon <= 8:
            return None
        rest = NORMAL[lt.tm_mon] * weight(lt.tm_mon) * max(0.0, 1 - lt.tm_mday / 30.5)
        m = lt.tm_mon
        while m != 5:
            m = m % 12 + 1
            rest += NORMAL[m] * weight(m)
        kwh = r * rest
        done = sum(v["kwh"] for d, v in self.days.items() if d >= self.season_start(now))
        out = {"kwh_rest_seizoen": round(kwh), "graaddagen_rest_normaal": round(rest),
               "kwh_seizoen_tot_nu": round(done), "kwh_seizoen_verwacht": round(done + kwh)}
        if price:
            out["kosten_rest_seizoen_eur"] = round(kwh * price)
        return out

    def marks_effect(self, now: float) -> list[dict]:
        out = []
        for day, text in self.marks[-10:]:
            t = time.mktime(time.strptime(day, "%Y-%m-%d"))
            before, nb = self.ratio(self._range(_day(t - 28 * 86400), day))
            after, na = self.ratio(self._range(day, _day(min(now, t + 28 * 86400) + 1)))
            eff = None if before is None or after is None else round((after - before) / before * 100)
            out.append({"datum": day, "aanpassing": text,
                        "kwh_per_gd_ervoor": None if before is None else round(before, 3),
                        "kwh_per_gd_erna": None if after is None else round(after, 3),
                        "verschil_pct": eff, "dagen_erna": na})
        return out

    def problem(self, now: float) -> str | None:
        last, n1 = self.window(now, 7, 0)
        prev, n2 = self.window(now, 35, 7)
        if last is None or prev is None or n1 < 5 or n2 < 14:
            return None
        if last > WORSE * prev:
            return (f"Verbruik per graaddag afgelopen week {last:.2f} kWh, {round((last / prev - 1) * 100)} % hoger "
                    f"dan de 4 weken ervoor ({prev:.2f}): lucht in het systeem, klep vast of iets open?")
        return None

    def summary(self, now: float, price: float | None) -> dict:
        lt = time.localtime(now)
        weeks = {}
        for w in range(8):
            r, n = self.window(now, 7 * (w + 1), 7 * w)
            label = time.strftime("%Y-W%V", time.localtime(now - 7 * w * 86400))
            weeks[label] = None if r is None else round(r, 3)
        months = {}
        for i in range(12):
            y, m = lt.tm_year, lt.tm_mon - i
            while m <= 0:
                m += 12
                y -= 1
            a = f"{y}-{m:02d}-01"
            b = f"{y + (m == 12)}-{m % 12 + 1:02d}-01"
            r, n = self.ratio(self._range(a, b))
            if n:
                months[a[:7]] = None if r is None else round(r, 3)
        season, ns = self.ratio(self._range(self.season_start(now), _day(now + 86400)))
        last7 = [self.days[d] for d in sorted(self.days)[-7:]]
        return {"per_week": weeks, "per_maand": months,
                "dit_stookseizoen": None if season is None else round(season, 3),
                "dagen_gemeten": len(self.days),
                "laatste_dagen": {d: self.days[d] for d in sorted(self.days)[-7:]},
                "graaddagen_laatste_7_dagen": round(sum(x["gd"] for x in last7), 1),
                "voorspelling": self.forecast(now, price),
                "aanpassingen": self.marks_effect(now)}

    def state(self, now: float) -> float | None:
        r, _n = self.window(now, 28, 0)
        return None if r is None else round(r, 3)
