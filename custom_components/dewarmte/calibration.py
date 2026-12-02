"""V4 punt 8: sensorkalibratie (puur Python, geen Home Assistant-imports).

* Handmeting: je geeft per kamer op wat een goede thermometer zegt. De correctie is het verschil met het
  kwartiergemiddelde van de kamersensor op dat moment; bij meerdere metingen het gemiddelde van de laatste drie
  (binnen een half jaar). De regeling rekent daarna met sensor + correctie.
* Bewaking: per kamer het dagelijkse mediane verschil tussen kamersensor en TRV-sensor. Verschuift dat ineens
  (> 1 K t.o.v. de week ervoor), dan is er iets veranderd: sensor verhangen, zon erop, TRV of sensor defect.
  Blijft een sensor uren precies gelijk terwijl de klep beweegt, dan lijkt hij vast te zitten.
"""
from __future__ import annotations

import time

MAX_OFFSET = 3.0
KEEP_REFS = 3
REF_MAX_AGE_S = 183 * 86400
SHIFT_K = 1.0
STUCK_S = 8 * 3600
KEEP_DAYS = 14


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


class Calibration:
    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.refs: dict[str, list[list[float]]] = {k: [list(r) for r in v] for k, v in (st.get("refs") or {}).items()}
        self.diff: dict[str, dict[str, list[float]]] = {k: dict(v) for k, v in (st.get("diff") or {}).items()}
        self.raw: dict[str, list[tuple[float, float]]] = {}     # laatste kwartier ruwe sensorwaarden
        self.last_change: dict[str, tuple[float, float]] = {}   # key -> (waarde, sinds)
        self._buf: dict[str, list[float]] = {}                  # verschillen van vandaag (wordt per dag een mediaan)

    def export(self) -> dict:
        return {"refs": self.refs, "diff": self.diff}

    # ---------------------------------------------------------------- correctie
    def offset(self, key: str, now: float | None = None) -> float:
        now = time.time() if now is None else now
        refs = [r for r in self.refs.get(key, []) if now - r[0] <= REF_MAX_AGE_S][-KEEP_REFS:]
        if not refs:
            return 0.0
        off = sum(h - s for _t, h, s in refs) / len(refs)
        return max(-MAX_OFFSET, min(MAX_OFFSET, off))

    def add_reference(self, key: str, now: float, hand: float) -> float | None:
        """Handmeting opslaan; geeft de nieuwe correctie, of None als er geen recente sensorwaarde is."""
        pts = [v for t, v in self.raw.get(key, []) if now - t <= 900]
        if not pts:
            return None
        sensor = sum(pts) / len(pts)
        refs = self.refs.setdefault(key, [])
        refs.append([now, round(hand, 2), round(sensor, 2)])
        del refs[:-KEEP_REFS * 2]
        return self.offset(key, now)

    def clear(self, key: str) -> None:
        self.refs.pop(key, None)

    def apply(self, key: str, now: float, raw: float | None) -> float | None:
        """Ruwe kamertemperatuur binnen; geeft de gecorrigeerde terug."""
        if raw is None:
            return None
        pts = [p for p in self.raw.get(key, []) if now - p[0] <= 900]
        pts.append((now, raw))
        self.raw[key] = pts
        lc = self.last_change.get(key)
        if lc is None or abs(lc[0] - raw) > 1e-6:
            self.last_change[key] = (raw, now)
        return round(raw + self.offset(key, now), 2)

    # ---------------------------------------------------------------- bewaking
    def feed_trv(self, key: str, now: float, room_raw: float | None, trv: float | None) -> None:
        if room_raw is None or trv is None:
            return
        day = _day(now)
        buf = self._buf.setdefault(key + "|" + day, [])
        buf.append(room_raw - trv)
        if len(buf) % 30 == 0 or len(buf) == 1:
            d = self.diff.setdefault(key, {})
            d[day] = [round(_median(buf), 2), len(buf)]
            for old in sorted(d)[:-KEEP_DAYS]:
                del d[old]
        for k in [k for k in self._buf if k.startswith(key + "|") and not k.endswith(day)]:
            del self._buf[k]

    def problems(self, key: str, name: str, now: float, valve_moving: bool = True) -> list[str]:
        out = []
        d = self.diff.get(key) or {}
        days = sorted(d)
        if len(days) >= 4:
            today = d[days[-1]]
            base = [d[x][0] for x in days[-8:-1] if d[x][1] >= 30]
            if today[1] >= 30 and len(base) >= 3:
                shift = today[0] - _median(base)
                if abs(shift) > SHIFT_K:
                    out.append(f"{name}: verschil kamersensor–TRV verschoven met {shift:+.1f} K "
                               "(sensor verplaatst, zon erop of defect?)")
        lc = self.last_change.get(key)
        if lc is not None and valve_moving and now - lc[1] > STUCK_S:
            out.append(f"{name}: kamersensor al {int((now - lc[1]) // 3600)} uur precies {lc[0]:.1f} °C (vast?)")
        return out

    def summary(self, key: str, now: float) -> dict:
        refs = [r for r in self.refs.get(key, []) if now - r[0] <= REF_MAX_AGE_S][-KEEP_REFS:]
        d = self.diff.get(key) or {}
        last = d[sorted(d)[-1]][0] if d else None
        return {"correctie_k": round(self.offset(key, now), 2),
                "handmetingen": [f"{time.strftime('%d-%m %H:%M', time.localtime(t))}: hand {h:.1f}, sensor {s:.1f}"
                                 for t, h, s in refs],
                "verschil_met_trv_k": last}
