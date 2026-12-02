"""DeWarmte Control - regeling van SunRain en Pomp T via DR164/MQTT."""
from __future__ import annotations

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

import logging
import os
import shutil

import yaml

from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from . import dashboard, schema
from .const import CONF_DASH_TARGET, CONF_PRICE, CONF_ROOM_CFG, CONF_ROOMS, DOMAIN, PLATFORMS
from .coordinator import DeWarmteCoordinator
from .rooms import parse_room_config
from .roomcfg import ROOM, effective_cfg, from_text, rooms_of

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT is niet beschikbaar")
    _migrate_rooms(hass, entry)
    coordinator = DeWarmteCoordinator(hass, entry)
    await coordinator.async_setup()
    await coordinator.async_config_entry_first_refresh()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    try:
        await _write_dashboard(hass, entry)
    except Exception:  # noqa: BLE001 - dashboard mag de regeling nooit tegenhouden
        _LOGGER.exception("Dashboard schrijven mislukt")
    return True


def _migrate_rooms(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """V4 punt 12: de tekstregel eenmalig omzetten naar een kamerkaart per kamer (tekst blijft als reserve)."""
    if rooms_of(entry):
        return
    try:
        from homeassistant.config_entries import ConfigSubentry
    except ImportError:            # oudere Home Assistant: tekstregel blijft gewoon werken
        return
    cfg = {**entry.data, **entry.options}
    from .const import CONF_CAPPED, CONF_SCHEDULES, CONF_TRV_ROOMS
    rooms = from_text(cfg.get(CONF_ROOM_CFG), cfg.get(CONF_SCHEDULES), cfg.get(CONF_TRV_ROOMS), cfg.get(CONF_CAPPED))
    for d in rooms:
        hass.config_entries.async_add_subentry(
            entry, ConfigSubentry(data=d, subentry_type=ROOM, title=d["name"], unique_id=d["key"]))
    if rooms:
        _LOGGER.warning("DeWarmte: %d kamers omgezet naar kamerkaarten (de oude tekstregel blijft als reserve)",
                        len(rooms))


async def _write_dashboard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Schrijft /config/www/dewarmte/*.svg en /config/dewarmte/dashboard.yaml met de echte entity-id's."""
    reg = er.async_get(hass)
    missing: list[str] = []

    def resolve(platform: str, key: str) -> str:
        eid = reg.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
        if eid is None:
            missing.append(f"{platform}.{key}")
            return f"{platform}.dewarmte_{slugify(key)}"
        return eid

    cfg = effective_cfg(entry)
    # Kamers met de eigen kamerregeling: de DeWarmte-thermostaat tonen, niet het oude (VTherm-)entity-id,
    # dat na de overstap vaak niet meer bestaat.
    own = {c.key: c for c in parse_room_config(cfg.get(CONF_ROOM_CFG))}
    rooms = [(reg.async_get_entity_id("climate", DOMAIN, f"{entry.entry_id}_room_{e.split('.', 1)[-1]}") or e)
             if e in own else e for e in cfg.get(CONF_ROOMS, [])]
    rooms += [reg.async_get_entity_id("climate", DOMAIN, f"{entry.entry_id}_room_{k.split('.', 1)[-1]}") or k
              for k in own if k not in cfg.get(CONF_ROOMS, [])]
    v4_rooms = [(c.name, c.sensor, resolve("sensor", f"v4_fc_{c.key.split('.', 1)[-1]}")) for c in own.values()]
    content = dashboard.build(resolve, rooms, cfg.get(CONF_PRICE), v4_rooms)
    www, out = hass.config.path("www", "dewarmte"), hass.config.path("dewarmte", "dashboard.yaml")

    def _write() -> None:
        os.makedirs(www, exist_ok=True)
        for name, fn in schema.FILES.items():
            with open(os.path.join(www, name), "w", encoding="utf-8") as fh:
                fh.write(fn())
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("# Automatisch gemaakt door DeWarmte Control bij elke start. Niet met de hand wijzigen.\n")
            yaml.safe_dump(content, fh, allow_unicode=True, sort_keys=False, width=120)
        shutil.move(tmp, out)

    await hass.async_add_executor_job(_write)
    target = (cfg.get(CONF_DASH_TARGET) or "").strip().strip("/")
    if target:
        try:
            await _write_into(hass, target, content)
        except Exception:  # noqa: BLE001 - dashboard mag de regeling nooit tegenhouden
            _LOGGER.exception("DeWarmte-pagina's in dashboard %s schrijven mislukt", target)
    if missing:
        _LOGGER.warning("Dashboard: %d entiteiten niet gevonden: %s", len(missing), ", ".join(missing[:10]))


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        coordinator: DeWarmteCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()
    return ok


PREFIX = "dw-"


def subviews(content: dict, target: str) -> list[dict]:
    """DeWarmte-tabbladen als subpagina's (dw-…) voor een ander dashboard, met terugknop naar Klimaat."""
    out = []
    for v in content.get("views", []):
        v = dict(v)
        v["path"] = PREFIX + v.get("path", "pagina")
        v["subview"] = True
        v["back_path"] = f"/{target}/klimaat"
        out.append(v)
    return out


def merge_views(cfg: dict, new: list[dict]) -> dict:
    """Eigen views (dw-…) vervangen, alle andere views ongemoeid laten (op hun plek)."""
    views = [v for v in cfg.get("views", []) if not str(v.get("path", "")).startswith(PREFIX)]
    return {**cfg, "views": views + new}


async def _write_into(hass: HomeAssistant, target: str, content: dict) -> None:
    """V4 punt 13: DeWarmte-pagina's in het gekozen storage-dashboard zetten (alleen de eigen dw-pagina's)."""
    ld = hass.data.get("lovelace")
    dashboards = getattr(ld, "dashboards", None) if ld is not None else None
    if dashboards is None and isinstance(ld, dict):
        dashboards = ld.get("dashboards")
    dash = (dashboards or {}).get(target)
    if dash is None or getattr(dash, "config", {}).get("mode", "storage") != "storage":
        _LOGGER.warning("Dashboard %s niet gevonden of geen UI-dashboard; DeWarmte-pagina's niet geschreven", target)
        return
    cfg = await dash.async_load(False)
    new = merge_views(cfg, subviews(content, target))
    if new != cfg:
        await dash.async_save(new)
        _LOGGER.info("DeWarmte-pagina's in dashboard %s bijgewerkt", target)
