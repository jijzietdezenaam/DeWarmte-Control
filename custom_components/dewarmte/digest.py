"""V4 punt 11: dagelijks overzicht van niet-urgente meldingen (puur Python).

Niet-urgente problemen (uit het uurrapport en meldingen als een warmtemeter-foutcode) worden verzameld en één keer
per dag als overzicht verstuurd. Urgente meldingen (storing, huis koelt af, vorst) gaan direct.
"""
from __future__ import annotations

import re
import time

QUIET = (22, 7)          # stille uren: niet-urgent wacht tot de ochtend


def quiet(now: float) -> bool:
    h = time.localtime(now).tm_hour
    return h >= QUIET[0] or h < QUIET[1]


def _key(text: str) -> str:
    return re.sub(r"[-+]?\d+([.,]\d+)?", "#", text)


class Digest:
    def __init__(self, st: dict | None = None) -> None:
        st = st or {}
        self.items: dict[str, dict] = {k: dict(v) for k, v in (st.get("items") or {}).items()}
        self.last_sent: str | None = st.get("last_sent")

    def export(self) -> dict:
        return {"items": self.items, "last_sent": self.last_sent}

    def add(self, now: float, text: str) -> None:
        k = _key(text)
        it = self.items.get(k)
        if it is None:
            self.items[k] = {"text": text, "first": now, "last": now, "n": 1}
        else:
            it.update(text=text, last=now, n=it["n"] + 1)

    def due(self, now: float, at: str) -> bool:
        """Is het tijd voor het overzicht (eenmaal per dag op of na `at`)?"""
        lt = time.localtime(now)
        try:
            hh, mm = (int(x) for x in at.split(":")[:2])
        except ValueError:
            hh, mm = 7, 30
        today = time.strftime("%Y-%m-%d", lt)
        return self.last_sent != today and (lt.tm_hour, lt.tm_min) >= (hh, mm)

    def build(self, now: float, header_lines: list[str]) -> tuple[str, str]:
        lines = list(header_lines)
        if self.items:
            lines.append("")
            lines.append("Afgelopen 24 uur:")
            for it in sorted(self.items.values(), key=lambda x: -x["n"])[:8]:
                when = time.strftime("%H:%M", time.localtime(it["last"]))
                times = f" ({it['n']}×, laatst {when})" if it["n"] > 1 else f" ({when})"
                lines.append(f"⚠️ {it['text']}{times}")
            if len(self.items) > 8:
                lines.append(f"… en nog {len(self.items) - 8}")
        else:
            lines.append("Geen meldingen in de afgelopen 24 uur ✅")
        n = len(self.items)
        title = "DeWarmte dagoverzicht" + (f": {n} melding" + ("" if n == 1 else "en") if n else "")
        return title, "\n".join(lines)

    def sent(self, now: float) -> None:
        self.items.clear()
        self.last_sent = time.strftime("%Y-%m-%d", time.localtime(now))
