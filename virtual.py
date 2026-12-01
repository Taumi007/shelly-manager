"""Virtuelle Geräte: Konfiguration speichern, Geräte prüfen und vorbereiten, Scripts verteilen, Zustand führen.

Die Typen selbst (Rollen, Optionen, Script-Konfiguration) stehen in vtypes.py, die Scripts unter vscripts/.
Ablauf: Typ und Geräte wählen → Prüfen (erreichbar, Passwort, feste IP, fremde Scripts, MQTT) →
Vorbereiten (aktuelle IP in UniFi fest reservieren) → Übertragen (Script, Zustand im KVS, Webhook am Sensor).
Alle 5 Minuten prüft der Manager, ob sich Adressen geändert haben, und lädt das Script dann neu hoch.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.core import Event, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from . import client, vtypes
from .const import DOMAIN, SHELLY
from .model import build_rows

if TYPE_CHECKING:
    from .inventory import Manager

_LOGGER = logging.getLogger(__name__)
SCRIPT_DIR = Path(__file__).parent / "vscripts"
CHUNK = 1000
SYNC_MINUTES = 5
SENSOR_WAIT = 180         # s, so lange wartet »Sensor einrichten« auf einen aufgeweckten Batterie-Sensor
ENT_RE = re.compile(r"-((temperature|humidity):\d+)(?:-.+)?$")
SIGNAL_VD = f"{DOMAIN}_vd_update"


class VirtualError(Exception):
    pass


def signal(vd_id: str) -> str:
    return f"{SIGNAL_VD}_{vd_id}"


class Virtual:
    def __init__(self, manager: Manager) -> None:
        self.m = manager
        self.hass = manager.hass
        self.cfg: dict[str, dict] = manager.data.setdefault("virtual", {})
        self._locks: dict[str, asyncio.Lock] = {}
        self._relays: dict[str, Callable[[], None]] = {}
        self._adders: dict[str, Callable[[dict], None]] = {}

    # ── Lebenszyklus ──────────────────────────────────────────────────────────
    def async_start(self) -> None:
        self.m._unsubs.append(async_track_time_interval(self.hass, self._sync, timedelta(minutes=SYNC_MINUTES),
                                                        name="shelly_manager virtual sync"))
        for vd in self.cfg.values():
            self._start_relay(vd)
        self.m._unsubs.append(self._stop_relays)

    def _stop_relays(self) -> None:
        for unsub in self._relays.values():
            unsub()
        self._relays.clear()

    def register_platform(self, platform: str, adder: Callable[[dict], None]) -> None:
        """Entitäts-Plattform meldet sich an; legt Entitäten für vorhandene und künftige Geräte an."""
        self._adders[platform] = adder
        for vd in self.cfg.values():
            if platform in vtypes.TYPES[vd["type"]].entities:
                adder(vd)

    # ── Katalog ───────────────────────────────────────────────────────────────
    def devices(self) -> dict[str, dict]:
        """Kurzbeschreibung aller Shellys für die Planung (vtypes)."""
        devs = self.m.collect()
        names = {r["mac"]: r["name"] for r in build_rows(devs, self.m.areas())}
        out = {}
        for d in devs:
            cfg = (d.get("shelly") or {}).get("config") or {}
            out[d["mac"]] = {"name": names.get(d["mac"], d["mac"]), "host": d.get("host"), "port": d.get("port"),
                             "gen": d.get("gen"), "sleeping": bool(d.get("sleeping")), "in_ha": bool(d.get("ha")),
                             "mqtt_prefix": (cfg.get("mqtt") or {}).get("topic_prefix")}
        return out

    def sources(self) -> dict:
        """Auswahl für den Assistenten: Ausgänge (mit/ohne Leistungsmessung) und Sensoren aller Geräte."""
        ent_reg = er.async_get(self.hass)
        devs = []
        shelly_entities: set[str] = set()
        for d in self.m.collect():
            if d.get("gen") == 1:
                continue
            ha = d.get("ha") or {}
            status = (d.get("shelly") or {}).get("status") or {}
            outs = []
            for key, ents in (ha.get("entities") or {}).items():
                comp = key.split(":")[0]
                if comp in ("switch", "light", "pm1") and (ents.get("switch") or ents.get("power")):
                    outs.append({"key": key, "entity_id": ents.get("switch"), "power": bool(ents.get("power"))
                                 or isinstance((status.get(key) or {}).get("apower"), (int, float))})
            sensors = {}
            if ha.get("entry_id"):
                for ent in er.async_entries_for_config_entry(ent_reg, ha["entry_id"]):
                    m = ENT_RE.search(ent.unique_id or "")
                    dc = ent.original_device_class or ent.device_class
                    if ent.domain == "sensor" and m and dc in ("temperature", "humidity") and not ent.disabled_by:
                        st = self.hass.states.get(ent.entity_id)
                        sensors.setdefault(m.group(1), {"key": m.group(1), "entity_id": ent.entity_id,
                                                        "value": st.state if st else None})
                        shelly_entities.add(ent.entity_id)
            for key in status:
                if key.split(":")[0] in ("temperature", "humidity") and key not in sensors:
                    val = status[key].get("tC" if key.startswith("temperature") else "rh")
                    sensors[key] = {"key": key, "entity_id": None, "value": val}
            if outs or sensors:
                devs.append({"mac": d["mac"], "host": d.get("host"), "sleeping": bool(d.get("sleeping")),
                             "outputs": sorted(outs, key=lambda x: x["key"]), "sensors": sorted(sensors.values(), key=lambda x: x["key"])})
        # Andere HA-Sensoren (nur mit Übertragung »Über Home Assistant«)
        others = []
        for st in self.hass.states.async_all("sensor"):
            dc = st.attributes.get("device_class")
            if dc in ("temperature", "humidity") and st.entity_id not in shelly_entities:
                others.append({"entity_id": st.entity_id, "name": st.attributes.get("friendly_name") or st.entity_id,
                               "kind": dc, "value": st.state})
        return {"devices": devs, "entities": sorted(others, key=lambda x: x["name"].casefold())}

    def public(self, vd: dict) -> dict:
        out = {k: v for k, v in vd.items() if k != "deploy"}
        out["deploy"] = {mac: {k: v for k, v in d.items() if k != "hash"} for mac, d in (vd.get("deploy") or {}).items()}
        out["modes"] = vtypes.TYPES[vd["type"]].modes_for(vd)
        try:
            p = vtypes.plan(vd, self.devices())
            out["plan"] = {"hosts": list(p["scripts"]), "fixed_ip": p["fixed_ip"], "webhooks": p["webhooks"],
                           "notes": p["notes"], "relay": p["relay"]}
            out["plan_error"] = None
        except vtypes.PlanError as err:
            out["plan"], out["plan_error"] = None, str(err)
        return out

    def list(self) -> list[dict]:
        return sorted((self.public(vd) for vd in self.cfg.values()), key=lambda x: x["name"].casefold())

    # ── Gerätezugriff ─────────────────────────────────────────────────────────
    async def _rpc(self, mac: str, method: str, params: dict | None = None, *, host: str | None = None) -> Any:
        if host is None:
            dev = self.m.collect_one(mac)
            if not dev or not dev.get("host"):
                raise VirtualError(f"{mac}: keine IP-Adresse bekannt")
            host, port = dev["host"], dev.get("port")
        else:
            port = None
        return await client.rpc(self.m.session, host, method, params, port=port, password=self.m.password_for(mac))

    def _name(self, mac: str) -> str:
        return (self.devices().get(mac) or {}).get("name") or mac

    # ── Prüfen ────────────────────────────────────────────────────────────────
    async def check(self, vd: dict) -> dict:
        """Plan + Prüfungen pro beteiligtem Gerät. Ändert nichts."""
        devices = self.devices()
        try:
            p = vtypes.plan(vd, devices)
        except vtypes.PlanError as err:
            return {"error": str(err), "devices": []}
        roles: dict[str, set[str]] = {}
        for mac in p["scripts"]:
            roles.setdefault(mac, set()).add("Script")
        for mac in p["fixed_ip"]:
            roles.setdefault(mac, set()).add("wird angesprochen")
        for w in p["webhooks"]:
            roles.setdefault(w["mac"], set()).add("Sensor (Webhook)")
        own = vtypes.SCRIPT_PREFIX + vd["id"]
        tr = (vd.get("options") or {}).get("transport")
        out = []
        for mac, rl in roles.items():
            d = devices.get(mac) or {}
            items: list[dict] = []
            if d.get("sleeping"):
                items.append({"code": "sleeping", "level": "info",
                              "text": "Batteriegerät – zum Einrichten Taste am Gerät drücken, damit es aufwacht"})
            else:
                try:
                    info = await self._rpc(mac, "Shelly.GetDeviceInfo")
                    items.append({"code": "online", "level": "ok", "text": f"erreichbar ({d.get('host')}, Firmware {info.get('ver')})"})
                    if info.get("auth_en") and ("wird angesprochen" in rl or "Script" in rl and p["webhooks"]):
                        items.append({"code": "auth", "level": "error",
                                      "text": "Gerätepasswort aktiv – andere Shellys können dieses Gerät dann nicht schalten. "
                                              "Passwort am Gerät abschalten oder ein anderes Gerät wählen."})
                    if "Script" in rl:
                        scripts = (await self._rpc(mac, "Script.List") or {}).get("scripts", [])
                        foreign = [s for s in scripts if s.get("name") != own and s.get("running")
                                   and not str(s.get("name", "")).startswith(("shelly-manager-", vtypes.SCRIPT_PREFIX))]
                        for s in foreign:
                            items.append({"code": "foreign_script", "level": "warn", "script_id": s["id"], "script": s.get("name"),
                                          "text": f"Eigenes Script »{s.get('name') or s['id']}« läuft – könnte dieselben Ausgänge schalten. "
                                                  "Beim Übertragen deaktivieren?"})
                        if len(scripts) >= 9 and not any(s.get("name") == own for s in scripts):
                            items.append({"code": "script_slots", "level": "error",
                                          "text": f"{len(scripts)} Scripts auf dem Gerät – kein Platz mehr für ein weiteres"})
                    if tr == "mqtt" and ("Script" in rl or "Sensor (Webhook)" in rl):
                        mq = await self._rpc(mac, "MQTT.GetStatus") or {}
                        items.append({"code": "mqtt", "level": "ok" if mq.get("connected") else "error",
                                      "text": "MQTT verbunden" if mq.get("connected") else "MQTT nicht verbunden"})
                except (client.ShellyError, VirtualError) as err:
                    items.append({"code": "offline", "level": "error", "text": f"nicht erreichbar: {err}"})
            if mac in p["fixed_ip"]:
                items.append(self._fixed_ip_check(mac, d))
            out.append({"mac": mac, "name": d.get("name") or mac, "host": d.get("host"), "roles": sorted(rl), "items": items})
        return {"error": None, "devices": out, "notes": p["notes"], "relay": p["relay"]}

    def _fixed_ip_check(self, mac: str, d: dict) -> dict:
        u = self.m.unifi.lookup(mac)
        host = d.get("host")
        if u is None:
            return {"code": "fixed_ip", "level": "warn", "text": "Feste IP nicht prüfbar (UniFi-Integration fehlt) – "
                    "ändert sich die Adresse, lädt der Manager das Script automatisch neu hoch"}
        if u.get("use_fixedip") and u.get("fixed_ip") == host:
            return {"code": "fixed_ip", "level": "ok", "text": f"feste IP {host}"}
        if u.get("use_fixedip") and u.get("fixed_ip"):
            return {"code": "fixed_ip", "level": "warn", "text": f"reserviert {u['fixed_ip']}, aktuell aber {host} – Gerät neu starten"}
        return {"code": "fixed_ip", "level": "warn", "fix": "fixed_ip" if u.get("found") and u.get("id") else None,
                "text": f"keine feste IP ({host or 'unbekannt'}) – Shellys sprechen sich direkt über die IP an"}

    async def fix_fixed_ip(self, macs: list[str]) -> list[dict]:
        """Aktuelle IP in UniFi fest reservieren – ohne Neustart und ohne Adresswechsel (HA bleibt verbunden)."""
        ops = []
        for mac in macs:
            u = self.m.unifi.lookup(mac)
            dev = self.m.collect_one(mac) or {}
            if not u or not u.get("found") or not u.get("id") or not u.get("network_id") or not dev.get("host"):
                continue
            ops.append({"mac": mac, "device": self._name(mac), "kind": "fixed_ip", "id": u["id"],
                        "old": u.get("ip") or "dynamisch", "new": dev["host"],
                        "data": {"use_fixedip": True, "fixed_ip": dev["host"], "network_id": u["network_id"]}})
        if not ops:
            return []
        return await self.m.unifi.apply(ops)

    # ── Speichern und Übertragen ──────────────────────────────────────────────
    def new_id(self) -> str:
        while True:
            vid = secrets.token_hex(3)
            if vid not in self.cfg and not vid.isdigit():
                return vid

    async def save(self, data: dict, deploy: bool = True, disable_scripts: list[dict] | None = None) -> dict:
        vid = data.get("id") or self.new_id()
        old = self.cfg.get(vid)
        vd = {"id": vid, "type": data["type"], "name": data["name"].strip() or vtypes.TYPES[data["type"]].label,
              "area_id": data.get("area_id"), "members": data.get("members") or {}, "options": data.get("options") or {},
              "state": vtypes.fit_state({**data, "id": vid}, (old or {}).get("state")),
              "deploy": (old or {}).get("deploy") or {}, "created_at": (old or {}).get("created_at") or time.time()}
        vtypes.plan(vd, self.devices())  # wirft PlanError mit verständlichem Text
        self.cfg[vid] = vd
        self.m._save()
        if old is None:
            for platform in vtypes.TYPES[vd["type"]].entities:
                if platform in self._adders:
                    self._adders[platform](vd)
        self._sync_area(vd)
        self._start_relay(vd)
        async_dispatcher_send(self.hass, signal(vid))
        result: dict[str, Any] = {"id": vid}
        if deploy:
            for s in disable_scripts or []:
                try:
                    await self._rpc(s["mac"], "Script.Stop", {"id": int(s["script_id"])})
                    await self._rpc(s["mac"], "Script.SetConfig", {"id": int(s["script_id"]), "config": {"enable": False}})
                except (client.ShellyError, VirtualError) as err:
                    _LOGGER.warning("Script %s auf %s nicht deaktiviert: %s", s.get("script_id"), s.get("mac"), err)
            result.update(await self.deploy(vid))
        return result

    async def deploy(self, vid: str) -> dict:
        lock = self._locks.setdefault(vid, asyncio.Lock())
        async with lock:
            return await self._deploy(vid)

    def _code(self, vd: dict, template: str, cfg: dict) -> tuple[str, str]:
        common = (SCRIPT_DIR / "_common.js").read_text(encoding="utf-8")
        body = (SCRIPT_DIR / f"{template}.js").read_text(encoding="utf-8")
        name = re.sub(r"[^\w äöüÄÖÜß()./-]", "", vd["name"])[:60]
        code = (common.replace("__CFG__", json.dumps(cfg, separators=(",", ":")))
                .replace("__KVS__", vtypes.KVS_PREFIX + vd["id"]).replace("__NAME__", name)
                .replace("__TYPE__", vd["type"]) + "\n" + body)
        return code, hashlib.sha1(code.encode()).hexdigest()[:12]

    async def _deploy(self, vid: str) -> dict:
        vd = self.cfg[vid]
        try:
            p = vtypes.plan(vd, self.devices())
        except vtypes.PlanError as err:
            raise VirtualError(str(err)) from err
        deploy = vd.setdefault("deploy", {})
        results: dict[str, Any] = {"scripts": {}, "webhooks": {}, "removed": []}
        # Script-Gerät gewechselt → altes Script entfernen
        for mac in [m for m in deploy if m not in p["scripts"]]:
            await self._remove_script(vd, mac)
            deploy.pop(mac, None)
            results["removed"].append(mac)
        for mac, s in p["scripts"].items():
            code, digest = await self.hass.async_add_executor_job(self._code, vd, s["template"], s["cfg"])
            entry = deploy.setdefault(mac, {})
            self.m._set_busy(mac, "running")
            try:
                sid = await self._upload(mac, vtypes.SCRIPT_PREFIX + vid, code)
                await self._rpc(mac, "KVS.Set", {"key": vtypes.KVS_PREFIX + vid, "value": vtypes.kvs_value(vd["state"])})
                await self._rpc(mac, "Script.Eval", {"id": sid, "code": "load()"})
                entry.update(script_id=sid, hash=digest, deployed_at=time.time(), error=None)
                results["scripts"][mac] = {"ok": True, "script_id": sid, "size": len(code)}
            except (client.ShellyError, VirtualError) as err:
                entry["error"] = str(err)
                results["scripts"][mac] = {"ok": False, "error": str(err)}
            finally:
                self.m.busy.pop(mac, None)
                self.m._emit_row(mac)
        for w in p["webhooks"]:
            host = deploy.get(w["host_mac"]) or {}
            if host.get("script_id") is None:
                continue
            if w["sleeping"]:
                # Batteriesensor: nur versuchen, falls er gerade wach ist; sonst wartet »Sensor einrichten«
                res = await self._webhook(vd, w, quick=True)
            else:
                res = await self._webhook(vd, w)
            results["webhooks"][w["mac"]] = res
        vd["deployed"] = all(r.get("ok") for r in results["scripts"].values())
        self.m._save()
        await self._push_relay_value(vd)
        async_dispatcher_send(self.hass, signal(vid))
        return results

    async def _upload(self, mac: str, name: str, code: str) -> int:
        res = await self._rpc(mac, "Script.List")
        sid = next((s["id"] for s in (res or {}).get("scripts", []) if s.get("name") == name), None)
        if sid is None:
            sid = (await self._rpc(mac, "Script.Create", {"name": name}))["id"]
        try:
            await self._rpc(mac, "Script.Stop", {"id": sid})
        except client.ShellyError:
            pass
        for i in range(0, len(code), CHUNK):
            await self._rpc(mac, "Script.PutCode", {"id": sid, "code": code[i:i + CHUNK], "append": i > 0})
        await self._rpc(mac, "Script.SetConfig", {"id": sid, "config": {"enable": True}})
        await self._rpc(mac, "Script.Start", {"id": sid})
        await asyncio.sleep(1)
        stat = await self._rpc(mac, "Script.GetStatus", {"id": sid}) or {}
        if not stat.get("running"):
            raise VirtualError(f"Script startet nicht: {(stat.get('error_msg') or stat.get('errors') or '?')!s:.160}")
        return sid

    async def _webhook(self, vd: dict, w: dict, quick: bool = False) -> dict:
        """Webhook am Sensor anlegen oder auf die aktuelle Adresse des Script-Geräts setzen."""
        host_entry = vd["deploy"][w["host_mac"]]
        host_dev = self.m.collect_one(w["host_mac"]) or {}
        url = vtypes.webhook_url(host_dev.get("host") or "", host_entry["script_id"], w["token"])
        sensor = self.m.collect_one(w["mac"]) or {}
        name = vtypes.SCRIPT_PREFIX + vd["id"]
        st = vd.setdefault("webhook", {})
        try:
            if quick and not await client.probe(self.m.session, sensor.get("host") or "", sensor.get("port")):
                raise VirtualError("schläft")
            hooks = (await self._rpc(w["mac"], "Webhook.List") or {}).get("hooks", [])
            mine = [h for h in hooks if h.get("name") == name]
            params = {"cid": w["cid"], "enable": True, "event": w["event"], "name": name, "urls": [url]}
            if mine and (mine[0].get("event") != w["event"] or mine[0].get("cid") != w["cid"]):
                # Ereignis/Kanal lassen sich nicht ändern → neu anlegen
                for old in mine:
                    await self._rpc(w["mac"], "Webhook.Delete", {"id": old["id"]})
                mine = []
            if mine:
                await self._rpc(w["mac"], "Webhook.Update", {"id": mine[0]["id"], "enable": True, "urls": [url]})
                for extra in mine[1:]:
                    await self._rpc(w["mac"], "Webhook.Delete", {"id": extra["id"]})
            else:
                await self._rpc(w["mac"], "Webhook.Create", params)
            st.update(mac=w["mac"], url=url, ok=True, at=time.time(), error=None)
            return {"ok": True, "url": url}
        except (client.ShellyError, VirtualError) as err:
            pending = quick or w["sleeping"]
            st.update(mac=w["mac"], url=url, ok=False, at=time.time(),
                      error=("Sensor schläft – Taste drücken und »Sensor einrichten« wählen" if pending else str(err)))
            return {"ok": False, "pending": pending, "error": str(err)}
        finally:
            self.m._save()

    async def setup_sensor(self, vid: str, wait: int = SENSOR_WAIT, progress: Callable[[str], None] | None = None) -> dict:
        """Wartet, bis ein Batteriesensor wach ist (Taste drücken), und richtet dann den Webhook ein."""
        vd = self.cfg[vid]
        p = vtypes.plan(vd, self.devices())
        if not p["webhooks"]:
            return {"ok": True, "skipped": True}
        w = p["webhooks"][0]
        sensor = self.m.collect_one(w["mac"]) or {}
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if sensor.get("host") and await client.probe(self.m.session, sensor["host"], sensor.get("port")):
                if progress:
                    progress("awake")
                res = await self._webhook(vd, w)
                async_dispatcher_send(self.hass, signal(vid))
                return res
            await asyncio.sleep(3)
            sensor = self.m.collect_one(w["mac"]) or sensor
        return {"ok": False, "error": "Sensor ist nicht aufgewacht"}

    async def _remove_script(self, vd: dict, mac: str) -> None:
        name = vtypes.SCRIPT_PREFIX + vd["id"]
        try:
            res = await self._rpc(mac, "Script.List")
            for s in (res or {}).get("scripts", []):
                if s.get("name") == name:
                    for method in ("Script.Stop", "Script.Delete"):
                        try:
                            await self._rpc(mac, method, {"id": s["id"]})
                        except client.ShellyError:
                            pass
            await self._rpc(mac, "KVS.Delete", {"key": vtypes.KVS_PREFIX + vd["id"]})
        except (client.ShellyError, VirtualError) as err:
            _LOGGER.info("Script von %s auf %s nicht entfernt: %s", vd["id"], mac, err)

    async def remove(self, vid: str) -> dict:
        vd = self.cfg.get(vid)
        if vd is None:
            return {"removed": False}
        problems = []
        for mac in list(vd.get("deploy") or {}):
            await self._remove_script(vd, mac)
        hook = vd.get("webhook") or {}
        if hook.get("mac"):
            try:
                hooks = (await self._rpc(hook["mac"], "Webhook.List") or {}).get("hooks", [])
                for h in hooks:
                    if h.get("name") == vtypes.SCRIPT_PREFIX + vid:
                        await self._rpc(hook["mac"], "Webhook.Delete", {"id": h["id"]})
            except (client.ShellyError, VirtualError) as err:
                problems.append(f"Webhook am Sensor nicht entfernt ({err}) – beim nächsten Aufwachen bitte manuell löschen")
        if (unsub := self._relays.pop(vid, None)) is not None:
            unsub()
        self.cfg.pop(vid, None)
        self.m._save()
        # HA-Gerät und Entitäten entfernen
        if (device := self._ha_device(vid)) is not None:
            dr.async_get(self.hass).async_remove_device(device.id)
        return {"removed": True, "problems": problems}

    # ── Zustand (Automatik, Modus, Sollwert) ──────────────────────────────────
    async def set_state(self, vid: str, changes: dict) -> dict:
        vd = self.cfg.get(vid)
        if vd is None:
            raise VirtualError("Unbekanntes virtuelles Gerät")
        state = vtypes.clamp_state(vd, changes)
        if state.get("md") not in (None, "off"):
            state["last_md"] = state["md"]
        vd["state"] = state
        self.m._save()
        async_dispatcher_send(self.hass, signal(vid))
        errors = []
        for mac, d in (vd.get("deploy") or {}).items():
            try:
                await self._rpc(mac, "KVS.Set", {"key": vtypes.KVS_PREFIX + vid, "value": vtypes.kvs_value(state)})
                if d.get("script_id") is not None:
                    await self._rpc(mac, "Script.Eval", {"id": d["script_id"], "code": "load()"})
            except (client.ShellyError, VirtualError) as err:
                errors.append(f"{self._name(mac)}: {err}")
        if errors:
            raise VirtualError("Gespeichert, aber nicht übertragen: " + "; ".join(errors))
        return state

    async def diag(self, vid: str) -> dict:
        vd = self.cfg.get(vid) or {}
        out = {}
        for mac, d in (vd.get("deploy") or {}).items():
            try:
                res = await self._rpc(mac, "Script.Eval", {"id": d["script_id"], "code": "diag()"})
                raw = (res or {}).get("result")
                out[mac] = json.loads(raw) if isinstance(raw, str) else raw
            except (client.ShellyError, VirtualError, ValueError, KeyError, TypeError) as err:
                out[mac] = {"error": str(err)}
        return out

    # ── Messwerte über HA nachliefern ─────────────────────────────────────────
    def _start_relay(self, vd: dict) -> None:
        if (unsub := self._relays.pop(vd["id"], None)) is not None:
            unsub()
        try:
            p = vtypes.plan(vd, self.devices())
        except vtypes.PlanError:
            return
        relay = p.get("relay")
        ent = self._relay_entity(vd, relay)
        if not ent:
            return

        @callback
        def changed(event: Event) -> None:
            new = event.data.get("new_state")
            if new is None or new.state in ("unknown", "unavailable", ""):
                return
            self.m._spawn(self._feed(vd["id"], new.state))

        self._relays[vd["id"]] = async_track_state_change_event(self.hass, [ent], changed)

    def _relay_entity(self, vd: dict, relay: dict | None) -> str | None:
        if not relay:
            return None
        if relay.get("entity_id"):
            return relay["entity_id"]
        sensor = (vd.get("members") or {}).get("sensor") or {}
        return self.sensor_entity(sensor.get("mac"), sensor.get("key"))

    def sensor_entity(self, mac: str | None, key: str | None) -> str | None:
        if not mac or not key:
            return None
        for entry in self.hass.config_entries.async_entries(SHELLY):
            if (entry.unique_id or "").replace(":", "").upper() != mac:
                continue
            for ent in er.async_entries_for_config_entry(er.async_get(self.hass), entry.entry_id):
                m = ENT_RE.search(ent.unique_id or "")
                if ent.domain == "sensor" and m and m.group(1) == key and not ent.disabled_by:
                    return ent.entity_id
        return None

    def current_entity(self, vd: dict) -> str | None:
        """HA-Entität mit dem Messwert (für die Anzeige im Thermostat)."""
        sensor = (vd.get("members") or {}).get("sensor") or {}
        return sensor.get("entity_id") or self.sensor_entity(sensor.get("mac"), sensor.get("key"))

    def actor_entities(self, vd: dict, role: str = "actors") -> list[str]:
        out = []
        actors = (vd.get("members") or {}).get(role) or []
        for a in actors if isinstance(actors, list) else [actors]:
            dev = self.m.collect_one(a.get("mac")) or {}
            ent = (((dev.get("ha") or {}).get("entities") or {}).get(a.get("key")) or {}).get("switch")
            if ent:
                out.append(ent)
        return out

    async def _feed(self, vid: str, value: str) -> None:
        vd = self.cfg.get(vid)
        if not vd:
            return
        try:
            v = float(value)
        except ValueError:
            return
        for mac, d in (vd.get("deploy") or {}).items():
            if d.get("script_id") is None:
                continue
            try:
                await self._rpc(mac, "Script.Eval", {"id": d["script_id"], "code": f'feed({v:g},"ha")'})
            except (client.ShellyError, VirtualError) as err:
                _LOGGER.debug("Messwert für %s nicht übertragen: %s", vid, err)

    async def _push_relay_value(self, vd: dict) -> None:
        try:
            ent = self._relay_entity(vd, vtypes.plan(vd, self.devices()).get("relay"))
        except vtypes.PlanError:
            return
        st = self.hass.states.get(ent) if ent else None
        if st is not None and st.state not in ("unknown", "unavailable", ""):
            await self._feed(vd["id"], st.state)

    # ── HA-Gerät ──────────────────────────────────────────────────────────────
    def _ha_device(self, vid: str):
        """HA-Gerät eines virtuellen Geräts (über die Geräte dieses Eintrags statt der veralteten Suche per Kennung)."""
        ident = (DOMAIN, f"vd_{vid}")
        for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.m.entry.entry_id):
            if ident in device.identifiers:
                return device
        return None

    def _sync_area(self, vd: dict) -> None:
        dev_reg = dr.async_get(self.hass)
        device = self._ha_device(vd["id"])
        if device is not None and (device.area_id != vd.get("area_id") or device.name != vd["name"]):
            dev_reg.async_update_device(device.id, area_id=vd.get("area_id"), name=vd["name"])

    # ── Abgleich ──────────────────────────────────────────────────────────────
    async def _sync(self, _now=None) -> None:
        """Adressen geändert? Script neu hochladen; Webhook am Sensor nachziehen."""
        devices = self.devices()
        for vid, vd in list(self.cfg.items()):
            if not vd.get("deployed") or self._locks.get(vid, asyncio.Lock()).locked():
                continue
            try:
                p = vtypes.plan(vd, devices)
            except vtypes.PlanError as err:
                vd["error"] = str(err)
                continue
            stale = False
            for mac, s in p["scripts"].items():
                _code, digest = await self.hass.async_add_executor_job(self._code, vd, s["template"], s["cfg"])
                if digest != (vd.get("deploy") or {}).get(mac, {}).get("hash"):
                    stale = True
            hook = vd.get("webhook") or {}
            for w in p["webhooks"]:
                host = (devices.get(w["host_mac"]) or {}).get("host")
                sid = ((vd.get("deploy") or {}).get(w["host_mac"]) or {}).get("script_id")
                if host and sid is not None and hook.get("url") != vtypes.webhook_url(host, sid, w["token"]):
                    stale = True
            if stale:
                _LOGGER.info("Virtuelles Gerät %s wird neu übertragen (Adresse geändert)", vd["name"])
                try:
                    await self.deploy(vid)
                except VirtualError as err:
                    vd["error"] = str(err)
