"""Sicherungen von Shellys: Gerätekonfiguration, Scripts, Webhooks, Zeitpläne, KVS und der HA-Stand.

Eine Sicherung reicht, um ein Gerät wiederherzustellen oder auf ein anderes (auch anderes Modell) zu übertragen:
- Gerät: Shelly.GetConfig, GetDeviceInfo, Scripts mit Code, Webhooks, Zeitpläne, KVS (ohne Manager-Schlüssel)
- HA: Geräte (Name, Bereich, Labels je Kanal) und Entitäten (Entity-ID, unique_id, eigene Anpassungen)
- Manager: UniFi-Eintrag, Fallback-Belegungen
Gespeichert im Store des Managers (»backups«), höchstens KEEP_PER_DEVICE je Gerät und KEEP_TOTAL insgesamt.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import client
from .const import SHELLY

if TYPE_CHECKING:
    from .inventory import Manager

_LOGGER = logging.getLogger(__name__)
KEEP_PER_DEVICE = 10
KEEP_TOTAL = 300
SUB_RE = re.compile(r"-(em:\d+-[abc]|[a-z0-9_]+:\d+)(?:-[a-z0-9_]+)?$")
def script_reliable(s: dict) -> bool:
    """Ist der gesicherte Script-Code vollständig? Sicherungen vor 0.3.1 lasen in Zeichen statt Bytes und konnten
    an den Nahtstellen (alle 2048 Bytes) kaputt sein – nur bei reinem ASCII oder kurzem Code waren sie sicher richtig."""
    code = s.get("code") or ""
    if s.get("v") == 2:
        return bool(s.get("complete"))
    return code.isascii() or len(code.encode("utf-8")) <= 2048


REASONS = {"manual": "manuell", "reset": "vor dem Zurücksetzen", "migrate": "vor dem Gerätewechsel", "import": "importiert"}


class Backups:
    def __init__(self, manager: Manager) -> None:
        self.m = manager
        self.hass = manager.hass
        self.store: dict[str, dict] = manager.data.setdefault("backups", {})
        # Frühere Sicherungen (eine je Gerät, beim Zurücksetzen angelegt) übernehmen
        old = manager.data.pop("reset_backups", None) or {}
        for mac, b in old.items():
            bid = self._new_id()
            self.store[bid] = {**b, "id": bid, "mac": mac, "reason": "reset"}

    def _new_id(self) -> str:
        while True:
            bid = time.strftime("%Y%m%d%H%M%S") + secrets.token_hex(2)
            if bid not in self.store:
                return bid

    # ── Lesen ─────────────────────────────────────────────────────────────────
    def get(self, bid: str) -> dict | None:
        return self.store.get(bid)

    def for_mac(self, mac: str) -> list[dict]:
        return sorted((b for b in self.store.values() if b.get("mac") == mac), key=lambda b: b.get("ts", 0), reverse=True)

    def latest(self, mac: str) -> dict | None:
        items = self.for_mac(mac)
        return items[0] if items else None

    def summary(self, b: dict) -> dict:
        cfg = b.get("config") or {}
        info = b.get("info") or {}
        ha = b.get("ha") or {}
        return {"id": b["id"], "mac": b.get("mac"), "ts": b.get("ts"), "reason": b.get("reason"),
                "reason_label": REASONS.get(b.get("reason"), b.get("reason")),
                "name": ((cfg.get("sys") or {}).get("device") or {}).get("name") or info.get("name"),
                "model": b.get("model") or info.get("model"), "app": info.get("app"), "gen": info.get("gen"),
                "fw": info.get("ver"), "host": b.get("host"), "note": b.get("note"),
                "complete": bool(b.get("config")), "entities": len(ha.get("registry_entities") or []),
                "scripts": len(b.get("scripts") or []), "webhooks": len(b.get("webhooks") or []),
                "schedules": len(b.get("schedules") or []), "kvs": len(b.get("kvs") or {}),
                "ha_name": ha.get("name_by_user") or ha.get("name"), "in_catalog": self.m.collect_one(b.get("mac") or "") is not None}

    def list(self) -> list[dict]:
        return sorted((self.summary(b) for b in self.store.values()), key=lambda s: s.get("ts") or 0, reverse=True)

    # ── Anlegen ───────────────────────────────────────────────────────────────
    async def create(self, mac: str, reason: str = "manual", note: str | None = None) -> dict:
        dev = self.m.collect_one(mac) or {"mac": mac}
        cache = self.m.data["cache"].get(mac) or {}
        sh = dev.get("shelly") or {}
        b: dict[str, Any] = {"id": self._new_id(), "mac": mac, "ts": time.time(), "reason": reason, "note": note,
                             "host": dev.get("host"), "model": dev.get("model"),
                             "info": sh.get("info") or cache.get("info"), "config": sh.get("config") or cache.get("config"),
                             "ha": {**(dev.get("ha") or {}), **self._registry(mac)},
                             "unifi": self.m.unifi.lookup(mac), "fallback": (self.m.data.get("fallback") or {}).get(mac)}
        warn = None
        if dev.get("host") and not dev.get("sleeping"):
            try:
                b["config"] = await self._call(dev, "Shelly.GetConfig")
                b["info"] = await self._call(dev, "Shelly.GetDeviceInfo")
                b.update(await self._extras(dev))
            except client.ShellyError as err:
                warn = f"nur zwischengespeicherte Konfiguration ({err})"
        elif dev.get("sleeping"):
            warn = "Akku-Gerät schläft – zwischengespeicherte Konfiguration"
        b["warning"] = warn
        self.store[b["id"]] = b
        self._trim(mac)
        self.m._save()
        self.m.emit({"kind": "changed"})
        return self.summary(b)

    async def _call(self, dev: dict, method: str, params: dict | None = None) -> Any:
        return await client.rpc(self.m.session, dev["host"], method, params, port=dev.get("port"),
                                password=self.m.password_for(dev["mac"]))

    async def _extras(self, dev: dict) -> dict:
        """Scripts (mit Code), Webhooks, Zeitpläne, KVS – fehlende Komponenten stillschweigend überspringen."""
        out: dict[str, Any] = {"scripts": [], "webhooks": [], "schedules": [], "kvs": {}}
        try:
            for s in ((await self._call(dev, "Script.List")) or {}).get("scripts", []):
                # Der Shelly zählt offset/len in Bytes – bei Umlauten weicht das von der Zeichenzahl ab.
                # Möglichst alles auf einmal lesen; wird doch zerteilt, mit Byte-Offsets weitermachen.
                code, offset, parts = "", 0, 0
                while True:
                    part = await self._call(dev, "Script.GetCode", {"id": s["id"], "offset": offset}) or {}
                    data = part.get("data") or ""
                    code += data
                    offset += len(data.encode("utf-8"))
                    parts += 1
                    if not part.get("left") or not data or parts > 64:
                        break
                # Ein an der Nahtstelle zerteiltes Zeichen kommt als Ersatzzeichen an → Code nicht vertrauenswürdig
                complete = "\ufffd" not in code and not (parts > 64)
                out["scripts"].append({"name": s.get("name"), "enable": s.get("enable"), "code": code, "complete": complete,
                                       "v": 2})
        except client.ShellyError:
            pass
        for method, key, field in (("Webhook.List", "webhooks", "hooks"), ("Schedule.List", "schedules", "jobs")):
            try:
                out[key] = ((await self._call(dev, method)) or {}).get(field, [])
            except client.ShellyError:
                pass
        try:
            items = ((await self._call(dev, "KVS.GetMany", {"match": "*"})) or {}).get("items", {})
            if isinstance(items, list):  # neuere Firmware: Liste mit key/value
                items = {i.get("key"): i for i in items if i.get("key")}
            out["kvs"] = {k: (v.get("value") if isinstance(v, dict) else v) for k, v in items.items()
                          if not str(k).startswith(("shm_", "shm-"))}
        except client.ShellyError:
            pass
        return out

    def _registry(self, mac: str) -> dict:
        """HA-Geräte und -Entitäten des Shelly-Eintrags mit allen Anpassungen des Nutzers."""
        entry = next((e for e in self.hass.config_entries.async_entries(SHELLY)
                      if (e.unique_id or "").replace(":", "").upper() == mac), None)
        if entry is None:
            return {}
        dev_reg, ent_reg = dr.async_get(self.hass), er.async_get(self.hass)
        devices = []
        for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            key = None
            for dom, ident in d.identifiers:
                m = SUB_RE.search(ident) if dom == SHELLY else None
                if m:
                    key = m.group(1)
            devices.append({"id": d.id, "key": key if d.via_device_id else None, "name": d.name,
                            "name_by_user": d.name_by_user, "area_id": d.area_id, "labels": sorted(d.labels or []),
                            "disabled_by": str(d.disabled_by) if d.disabled_by else None})
        entities = []
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            entities.append({
                "id": e.id, "entity_id": e.entity_id, "unique_id": e.unique_id, "domain": e.domain,
                "device_id": e.device_id, "name": e.name, "original_name": e.original_name, "icon": e.icon,
                "area_id": e.area_id, "labels": sorted(e.labels or []), "aliases": sorted(a for a in (e.aliases or []) if isinstance(a, str)),
                "disabled_by": str(e.disabled_by) if e.disabled_by else None,
                "hidden_by": str(e.hidden_by) if e.hidden_by else None,
                "device_class": e.device_class, "unit_of_measurement": e.unit_of_measurement,
                "options": {k: dict(v) for k, v in (e.options or {}).items()},
            })
        return {"entry_id": entry.entry_id, "entry_title": entry.title, "registry_devices": devices,
                "registry_entities": sorted(entities, key=lambda x: x["entity_id"])}

    def _trim(self, mac: str) -> None:
        for b in self.for_mac(mac)[KEEP_PER_DEVICE:]:
            self.store.pop(b["id"], None)
        if len(self.store) > KEEP_TOTAL:
            for bid in sorted(self.store, key=lambda k: self.store[k].get("ts", 0))[:len(self.store) - KEEP_TOTAL]:
                del self.store[bid]

    # ── Löschen / Import ──────────────────────────────────────────────────────
    def delete(self, bid: str) -> bool:
        gone = self.store.pop(bid, None) is not None
        if gone:
            self.m._save()
            self.m.emit({"kind": "changed"})
        return gone

    def delete_mac(self, mac: str) -> int:
        ids = [b["id"] for b in self.for_mac(mac)]
        for bid in ids:
            self.store.pop(bid, None)
        if ids:
            self.m._save()
        return len(ids)

    def import_(self, data: dict) -> dict:
        """Heruntergeladene Sicherung wieder einlesen (neue Kennung, Grund »importiert«)."""
        if not isinstance(data, dict) or not data.get("mac") or not isinstance(data.get("config"), dict):
            raise ValueError("Keine gültige Shelly-Manager-Sicherung")
        b = {**data, "id": self._new_id(), "reason": "import", "imported_at": time.time()}
        b.setdefault("ts", time.time())
        self.store[b["id"]] = b
        self.m._save()
        self.m.emit({"kind": "changed"})
        return self.summary(b)
