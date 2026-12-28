"""Fallback-Modus: Shelly-Script übernimmt Tasten, wenn Home Assistant nicht erreichbar ist.

Ablauf:
- Pro Gerät eine Liste von Belegungen (Doppeltaster / Einzeltaster / Schalter auf beliebigen Eingängen)
  mit Zielen (Hue-Lampe/-Raum inkl. Szenen, andere Shellys, eigener Ausgang).
- Der Manager erzeugt daraus ein Script (fallback_script.js + eingebettete Konfiguration) und lädt es hoch.
- Herzschlag: HA schreibt einmal pro Minute einen Zeitstempel in den KVS des Shellys. Bleibt er aus,
  übernimmt das Script. Der Shelly fragt selbst nie nach – keine zusätzliche Last im Netz.
- Hue-Dimmschalter und -Bewegungsmelder (fallback_sensors.js): nur solange HA weg ist, fragt der Shelly
  die belegten Sensoren reihum bei der Bridge ab.
- Übergabe: Hat ein Melder während des Ausfalls Licht eingeschaltet, holt der Manager nach dem nächsten
  Herzschlag dessen Aus-Timer ab (hsTake). Meldet der Melder in HA noch Bewegung, übernehmen die normalen
  Automationen; sonst schaltet der Manager nach der Restzeit aus, außer vorher kommt wieder Bewegung.
- Ändert sich die IP eines Ziel-Shellys, wird das Script mit der neuen Adresse neu hochgeladen.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval

from . import client

if TYPE_CHECKING:
    from .inventory import Manager

_LOGGER = logging.getLogger(__name__)
SCRIPT_NAME = "shelly-manager-fallback"
TEMPLATE = Path(__file__).parent / "fallback_script.js"
SENSORS = Path(__file__).parent / "fallback_sensors.js"   # nur angehängt, wenn Hue-Sensoren belegt sind
HEARTBEAT = 60          # s zwischen zwei Herzschlägen
TIMEOUT = 180           # s ohne Herzschlag → Script übernimmt (nur wenn der WebSocket nie verbunden war)
GRACE = 15              # s getrennter WebSocket → Script übernimmt (greift auch bei HA-Neustarts)
SYNC_EVERY = 5          # jeder n-te Herzschlag prüft, ob sich Ziel-Adressen geändert haben
CHUNK = 1000            # Zeichen pro Script.PutCode
TYPE = {"double": "d", "single": "s", "switch": "w", "hue_button": "hb", "hue_motion": "hm"}
SENSOR_TYPES = ("hue_button", "hue_motion")
OFF_AFTER = 120         # s ohne Bewegung → aus (Voreinstellung für Hue-Bewegungsmelder)


class FallbackError(Exception):
    pass


class Fallback:
    def __init__(self, manager: Manager) -> None:
        self.m = manager
        self.hass = manager.hass
        self.cfg: dict[str, dict] = manager.data.setdefault("fallback", {})
        # Gemeinsame Einstellungen: feste Hue-Adresse statt der aus der Hue-Integration
        self.settings: dict = manager.data.setdefault("fallback_settings", {})
        self._template: str | None = None
        self._tick = 0
        self._sem = asyncio.Semaphore(4)
        self._locks: dict[str, asyncio.Lock] = {}
        self._handover: dict[tuple[str, int], list] = {}   # (mac, Belegung) → Abmelder der Übernahme

    def async_start(self) -> None:
        self.m._unsubs.append(async_track_time_interval(self.hass, self._heartbeat, timedelta(seconds=HEARTBEAT),
                                                        name="shelly_manager fallback heartbeat"))
        self.m._unsubs.append(self._drop_all_handovers)

    # ── Hue ───────────────────────────────────────────────────────────────────
    def hue_bridge(self) -> dict | None:
        """Bridge für die Scripts: Schlüssel aus der Hue-Integration, Adresse von dort oder fest eingestellt."""
        for entry in self.hass.config_entries.async_entries("hue"):
            if entry.state is ConfigEntryState.LOADED and entry.data.get("api_key") and entry.data.get("host"):
                host = (self.settings.get("hue_host") or "").strip() or entry.data["host"]
                return {"host": host, "key": entry.data["api_key"], "title": entry.title, "auto_host": entry.data["host"]}
        return None

    def hue_info(self) -> dict:
        b = self.hue_bridge()
        return {"available": b is not None, "auto_host": b["auto_host"] if b else None,
                "override": self.settings.get("hue_host") or None, "used": b["host"] if b else None,
                "title": b["title"] if b else None}

    async def set_hue_host(self, host: str | None) -> dict:
        """Feste Hue-Adresse setzen (leer = aus der Hue-Integration) und alle Fallback-Scripts neu hochladen."""
        host = (host or "").strip().removeprefix("https://").removeprefix("http://").strip("/") or None
        if host:
            self.settings["hue_host"] = host
        else:
            self.settings.pop("hue_host", None)
        self.m._save()
        results = {}
        for mac, c in list(self.cfg.items()):
            if not (c.get("enabled") and c.get("script_id") is not None):
                continue
            if not any(t.get("kind") == "hue" for b in c.get("bindings") or [] for t in b.get("targets") or []):
                continue
            try:
                await self.deploy(mac)
                results[mac] = None
            except FallbackError as err:
                results[mac] = str(err)
        return {**self.hue_info(), "redeployed": results}

    async def check_hue(self, mac: str, host: str | None = None) -> dict:
        """Kommt der Shelly an die Bridge? Der Shelly selbst ruft /api/config auf (öffentlich, ohne Schlüssel)."""
        host = (host or "").strip().removeprefix("https://").removeprefix("http://").strip("/") or (self.hue_bridge() or {}).get("host")
        if not host:
            raise FallbackError("Keine Hue-Bridge bekannt")
        t0 = time.monotonic()
        try:
            res = await self._rpc(mac, "HTTP.GET", {"url": f"https://{host}/api/config", "ssl_ca": "*", "timeout": 5}) or {}
        except client.ShellyError as err:
            return {"ok": False, "host": host, "error": str(err), "ms": int((time.monotonic() - t0) * 1000)}
        ms = int((time.monotonic() - t0) * 1000)
        name = None
        try:
            name = json.loads(res.get("body") or "{}").get("name")
        except ValueError:
            pass
        ok = res.get("code") == 200 and name is not None
        return {"ok": ok, "host": host, "ms": ms, "code": res.get("code"), "name": name,
                "error": None if ok else f"Antwort {res.get('code')}: {(res.get('body') or '')[:80]}"}

    async def hue_targets(self) -> dict:
        """Lampen, Räume/Zonen (grouped_light) und Szenen direkt von der Bridge (CLIP v2)."""
        bridge = self.hue_bridge()
        if bridge is None:
            return {"available": False}
        headers = {"hue-application-key": bridge["key"]}
        out: dict[str, Any] = {}
        async with aiohttp.ClientSession() as session:
            for rtype in ("light", "grouped_light", "room", "zone", "scene", "device", "button", "motion", "light_level"):
                try:
                    async with session.get(f"https://{bridge['host']}/clip/v2/resource/{rtype}", headers=headers,
                                           ssl=False, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                        out[rtype] = (await resp.json()).get("data", [])
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
                    raise FallbackError(f"Hue-Bridge nicht erreichbar: {err}") from err
        # Das Script nutzt die lokale v1-API (HTTP ohne TLS – auf dem Shelly deutlich schneller),
        # deshalb zu jeder Ressource die v1-Kennung (»/lights/12«, »/groups/3«, »/scenes/abc«)
        gl_v1 = {g["id"]: g.get("id_v1") for g in out.get("grouped_light", [])}
        group_of = {}  # room/zone-id → grouped_light-id
        room_of_device = {}
        groups = []
        for kind in ("room", "zone"):
            for g in out.get(kind, []):
                gl = next((s["rid"] for s in g.get("services", []) if s.get("rtype") == "grouped_light"), None)
                if kind == "room":
                    for ch in g.get("children", []):
                        room_of_device[ch.get("rid")] = g["metadata"]["name"]
                if gl and gl_v1.get(gl):
                    group_of[g["id"]] = gl
                    groups.append({"id": gl, "rtype": "grouped_light", "v1": gl_v1[gl],
                                   "name": f"{g['metadata']['name']} ({'Raum' if kind == 'room' else 'Zone'})"})
        lights = [{"id": li["id"], "rtype": "light", "v1": li.get("id_v1"),
                   "name": f"{room_of_device.get(li.get('owner', {}).get('rid'), '')} {li['metadata']['name']}".strip()}
                  for li in out.get("light", []) if li.get("id_v1")]
        scenes = [{"id": sc["id"], "v1": sc.get("id_v1"), "name": sc["metadata"]["name"],
                   "group": group_of.get(sc.get("group", {}).get("rid")),
                   "group_v1": gl_v1.get(group_of.get(sc.get("group", {}).get("rid")))}
                  for sc in out.get("scene", []) if sc.get("id_v1")]
        return {"available": True, "bridge": bridge["title"],
                "targets": sorted(groups, key=lambda x: x["name"]) + sorted(lights, key=lambda x: x["name"]),
                "scenes": sorted(scenes, key=lambda x: x["name"]), "sensors": _hue_sensors(out, room_of_device)}

    # ── Konfiguration ─────────────────────────────────────────────────────────
    def get(self, mac: str) -> dict:
        return self.cfg.get(mac) or {"enabled": False, "bindings": []}

    def compile(self, mac: str, warnings: list[str] | None = None) -> dict:
        """Belegungen → kompakte Script-Konfiguration (Ziel-IPs aufgelöst).

        Ein Shelly-Ziel ohne bekannte IP (z. B. zurückgesetzt) wird übersprungen und in warnings vermerkt –
        sonst ließe sich das Script gar nicht mehr aktualisieren (etwa nach einer neuen Hue-Adresse).
        """
        conf = self.get(mac)
        hue = None
        out_b = []
        warnings = warnings if warnings is not None else []
        sensors: list[dict] = []
        for n, b in enumerate(conf["bindings"]):
            if b["type"] in SENSOR_TYPES:
                sen = b.get("sensor") or {}
                if not sen.get("v1"):
                    raise FallbackError(f"Belegung {n + 1}: bitte einen Hue-Sensor wählen")
                hue = hue or self.hue_bridge()
                if hue is None:
                    raise FallbackError("Hue-Integration nicht geladen")
                e = {"b": n, "id": sen["v1"].rsplit("/", 1)[-1], "m": "b" if b["type"] == "hue_button" else "m"}
                if e["m"] == "m":
                    e["off"] = int(b.get("off_after") or OFF_AFTER)
                    if b.get("dark") and sen.get("light_v1"):
                        e["ll"] = sen["light_v1"].rsplit("/", 1)[-1]
                        if not any(x["m"] == "l" and x["id"] == e["ll"] for x in sensors):
                            sensors.append({"b": n, "id": e["ll"], "m": "l"})
                sensors.append(e)
            targets = []
            for t in b.get("targets", []):
                if t["kind"] == "hue":
                    hue = hue or self.hue_bridge()
                    if hue is None:
                        raise FallbackError("Hue-Integration nicht geladen")
                    if not t.get("v1"):
                        raise FallbackError(f"Hue-Ziel »{t.get('name')}« bitte neu auswählen")
                    # »/lights/12« → lights/12/state, »/groups/3« → groups/3/action
                    path = t["v1"].strip("/")
                    targets.append({"k": "h", "p": path + ("/state" if path.startswith("lights/") else "/action")})
                elif t["kind"] == "shelly":
                    dev = self.m.collect_one(t["mac"])
                    if not dev or not dev.get("host"):
                        warnings.append(f"Ziel »{t.get('name') or t['mac']}« übersprungen (keine bekannte IP)")
                        continue
                    y = {"k": "y", "ip": dev["host"], "ch": int(t.get("channel", 0))}
                    if dev.get("gen") == 1:
                        # Gen1 kennt kein RPC: /light/0?turn=… bzw. /relay/0?turn=…
                        y["g1"] = "light" if t.get("component") == "light" else "relay"
                    elif t.get("component") == "light":
                        y["c"] = "Light"  # Dimmer: Light.Set/Toggle statt Switch.*
                    targets.append(y)
                elif t["kind"] == "local":
                    targets.append({"k": "l", "ch": int(t.get("channel", 0))})
            # Szenen: [Gruppe, Szene] in v1, Abruf über groups/<id>/action {"scene": …}
            scenes = []
            for sc in b.get("scenes", [])[:3]:  # Reihenfolge = Zyklus, höchstens drei
                if isinstance(sc, dict) and sc.get("v1") and sc.get("group_v1"):
                    scenes.append([sc["group_v1"].strip("/") + "/action", sc["v1"].rsplit("/", 1)[-1]])
            out_b.append({"n": n, "t": TYPE[b["type"]], "i": [int(i) for i in b.get("inputs") or []], "dim": bool(b.get("dim", True)),
                          "g": targets, "sc": scenes})
        cfg: dict[str, Any] = {"timeout": TIMEOUT, "grace": GRACE, "ws": True, "b": out_b}
        if sensors:
            cfg["hs"] = sensors
        if hue:
            # v1-API über HTTPS (die Bridge leitet HTTP um); ein Befehl dauert auf dem Shelly ca. 1,3 s
            cfg["hue"] = "https://" + hue["host"] + "/api/" + hue["key"] + "/"
        return cfg

    @staticmethod
    def _templates() -> tuple[str, str]:
        # Bei jedem Erzeugen frisch lesen (im Executor), damit Script-Updates ohne Neustart greifen
        return TEMPLATE.read_text(encoding="utf-8"), SENSORS.read_text(encoding="utf-8")

    @staticmethod
    def build(templates: tuple[str, str], cfg: dict) -> tuple[str, str]:
        main, sensors = templates
        code = main.replace("__CFG__", json.dumps(cfg, separators=(",", ":")))
        if cfg.get("hs"):
            code += "\n" + sensors
        return code, hashlib.sha1(code.encode()).hexdigest()[:12]

    async def script(self, mac: str, warnings: list[str] | None = None) -> tuple[str, str]:
        """Script erzeugen. Die Konfiguration entsteht in der Ereignisschleife (liest Registries und
        Config-Einträge – das ist aus einem Executor-Thread nicht sicher), nur das Lesen der Vorlagen läuft im Executor."""
        cfg = self.compile(mac, warnings)
        return self.build(await self.hass.async_add_executor_job(self._templates), cfg)

    # ── Gerät ─────────────────────────────────────────────────────────────────
    async def _rpc(self, mac: str, method: str, params: dict | None = None) -> Any:
        dev = self.m.collect_one(mac)
        if not dev or not dev.get("host"):
            raise FallbackError("Gerät nicht erreichbar")
        return await client.rpc(self.m.session, dev["host"], method, params, port=dev.get("port"),
                                password=self.m.password_for(mac))

    async def _script_id(self, mac: str, create: bool) -> int | None:
        res = await self._rpc(mac, "Script.List")
        for s in (res or {}).get("scripts", []):
            if s.get("name") == SCRIPT_NAME:
                return s["id"]
        if not create:
            return None
        return (await self._rpc(mac, "Script.Create", {"name": SCRIPT_NAME}))["id"]

    async def save(self, mac: str, bindings: list[dict], enabled: bool = True) -> dict:
        # Bestehende Einträge (Script-ID, »dauerhaft aktiv«, gemerkte WebSocket-Einstellung) behalten –
        # nur Belegungen und Schalter ersetzen. Früher ging hier »always« und »prev_ws« verloren.
        self.cfg.setdefault(mac, {}).update(enabled=enabled, bindings=bindings)
        self.m._save()
        if not enabled or not bindings:
            await self.remove(mac, keep_config=True)
            return {"deployed": False}
        return await self.deploy(mac)

    def ws_url(self) -> str:
        """Adresse, unter der HA ausgehende Shelly-WebSockets annimmt (wie die Shelly-Integration sie bildet)."""
        try:
            from homeassistant.components.shelly.utils import get_rpc_ws_url
            url = get_rpc_ws_url(self.hass)
            if url:
                return url
        except Exception:  # noqa: BLE001 – Fallback auf eigene Ermittlung
            pass
        from homeassistant.helpers.network import get_url
        base = get_url(self.hass, allow_external=False, allow_cloud=False, prefer_external=False, require_ssl=False)
        return base.replace("http://", "ws://").replace("https://", "wss://").rstrip("/") + "/api/shelly/ws"

    async def _ensure_ws(self, mac: str) -> bool:
        """Ausgehenden WebSocket zu HA einschalten; vorherige Einstellung merken. True = Neustart nötig."""
        url = self.ws_url()
        cur = await self._rpc(mac, "Ws.GetConfig") or {}
        if cur.get("enable") and cur.get("server") == url:
            return False
        self.cfg[mac].setdefault("prev_ws", {"enable": bool(cur.get("enable")), "server": cur.get("server")})
        res = await self._rpc(mac, "Ws.SetConfig", {"config": {"enable": True, "server": url}}) or {}
        return bool(res.get("restart_required"))

    async def deploy(self, mac: str) -> dict:
        # Nie zwei Uploads gleichzeitig auf dasselbe Gerät (sonst mischen sich die PutCode-Teilstücke)
        lock = self._locks.setdefault(mac, asyncio.Lock())
        async with lock:
            return await self._deploy(mac)

    async def _deploy(self, mac: str) -> dict:
        warnings: list[str] = []
        code, digest = await self.script(mac, warnings)
        self.m._set_busy(mac, "running")
        try:
            sid = await self._script_id(mac, create=True)
            try:
                await self._rpc(mac, "Script.Stop", {"id": sid})
            except client.ShellyError:
                pass
            for i in range(0, len(code), CHUNK):
                await self._rpc(mac, "Script.PutCode", {"id": sid, "code": code[i:i + CHUNK], "append": i > 0})
            await self._rpc(mac, "Script.SetConfig", {"id": sid, "config": {"enable": True}})
            await self._rpc(mac, "Script.Start", {"id": sid})
            # Kurz prüfen, ob das Script wirklich läuft (z. B. Syntaxfehler nach gestörtem Upload)
            await asyncio.sleep(1)
            stat = await self._rpc(mac, "Script.GetStatus", {"id": sid}) or {}
            if not stat.get("running"):
                raise client.ShellyError(f"Script startet nicht: {(stat.get('error_msg') or stat.get('errors') or '?')!s:.120}")
            await self._rpc(mac, "KVS.Set", {"key": "shm_hb", "value": str(int(time.time()))})
            restart = await self._ensure_ws(mac)
            self.cfg[mac].update(script_id=sid, hash=digest, deployed_at=time.time(), error=None,
                                 warning="; ".join(warnings) or None)
            if restart:
                await self._rpc(mac, "Shelly.Reboot", {"delay_ms": 500})
            return {"deployed": True, "script_id": sid, "size": len(code), "rebooted": restart}
        except client.ShellyError as err:
            self.cfg[mac]["error"] = str(err)
            raise FallbackError(f"Hochladen fehlgeschlagen: {err}") from err
        finally:
            self.m._save()
            self.m.busy.pop(mac, None)
            self.m._emit_row(mac)

    async def remove(self, mac: str, keep_config: bool = False) -> None:
        sid = await self._script_id(mac, create=False)
        if sid is not None:
            for method in ("Script.Stop", "Script.Delete"):
                try:
                    await self._rpc(mac, method, {"id": sid})
                except client.ShellyError:
                    pass
        for key in ("shm_hb", "shm_force"):
            try:
                await self._rpc(mac, "KVS.Delete", {"key": key})
            except client.ShellyError:
                pass
        prev = (self.cfg.get(mac) or {}).pop("prev_ws", None)
        if prev is not None:
            try:
                await self._rpc(mac, "Ws.SetConfig", {"config": prev})
            except client.ShellyError as err:
                _LOGGER.warning("WebSocket-Einstellung von %s nicht zurückgesetzt: %s", mac, err)
        if keep_config and mac in self.cfg:
            self.cfg[mac].update(enabled=False, script_id=None, hash=None)
        else:
            self.cfg.pop(mac, None)
        self.m._save()

    async def test(self, mac: str, input_idx: int, event: str) -> Any:
        sid = (self.cfg.get(mac) or {}).get("script_id")
        if sid is None:
            raise FallbackError("Fallback ist auf diesem Gerät nicht eingerichtet")
        return await self._rpc(mac, "Script.Eval", {"id": sid, "code": f"test({int(input_idx)},{json.dumps(event)})"})

    async def test_action(self, mac: str, binding: int, action: str) -> Any:
        """Aktion einer Belegung direkt auslösen (für Hue-Sensor-Belegungen ohne eigenen Eingang)."""
        sid = (self.cfg.get(mac) or {}).get("script_id")
        if sid is None:
            raise FallbackError("Fallback ist auf diesem Gerät nicht eingerichtet")
        code = f"Timer.set(10,false,function(){{act(CFG.b[{int(binding)}],{json.dumps(action)})}})"
        return await self._rpc(mac, "Script.Eval", {"id": sid, "code": code})

    # ── Herzschlag und Adress-Abgleich ────────────────────────────────────────
    async def _heartbeat(self, _now=None) -> None:
        self._tick += 1
        active = [mac for mac, c in self.cfg.items() if c.get("enabled") and c.get("script_id") is not None]
        stamp = str(int(time.time()))

        async def beat(mac: str) -> None:
            async with self._sem:
                try:
                    await self._rpc(mac, "KVS.Set", {"key": "shm_hb", "value": stamp})
                    self.cfg[mac]["last_beat"] = time.time()
                    if any(b.get("type") == "hue_motion" for b in self.cfg[mac].get("bindings", [])):
                        await self._take(mac)
                except (client.ShellyError, FallbackError) as err:
                    _LOGGER.debug("Herzschlag an %s fehlgeschlagen: %s", mac, err)
                if self._tick % SYNC_EVERY == 0:
                    await self._sync(mac)

        results = await asyncio.gather(*(beat(m) for m in active), return_exceptions=True)
        for mac, res in zip(active, results):
            if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                _LOGGER.warning("Fallback-Herzschlag für %s: unerwarteter Fehler", mac, exc_info=res)

    # ── Übergabe der Melder-Timer an HA ───────────────────────────────────────
    async def _take(self, mac: str) -> None:
        """Vom Melder während des Ausfalls eingeschaltete Belegungen beim Script abholen (nach dem Herzschlag)."""
        sid = self.cfg[mac].get("script_id")
        try:
            res = await self._rpc(mac, "Script.Eval", {"id": sid, "code": "hsTake()"})
        except client.ShellyError as err:
            _LOGGER.debug("Fallback %s: Übergabe nicht abgefragt (%s)", mac, err)   # z. B. altes Script
            return
        raw = (res or {}).get("result")
        if not raw or not isinstance(raw, str):
            return
        try:
            items = json.loads(raw)
        except ValueError:
            return
        for n, rem in items:
            self._adopt(mac, int(n), int(rem))

    def _motion_entity(self, hue_device_id: str | None) -> str | None:
        """Bewegungs-Entität der Hue-Integration zum Hue-Gerät (Kennung aus der Bridge, CLIP v2)."""
        if not hue_device_id:
            return None
        devreg = dr.async_get(self.hass)
        # über die Hue-Einträge suchen – async_get_device(identifiers=…) ist veraltet
        dev = next((d for e in self.hass.config_entries.async_entries("hue")
                    for d in dr.async_entries_for_config_entry(devreg, e.entry_id)
                    if ("hue", hue_device_id) in d.identifiers), None)
        if dev is None:
            return None
        for ent in er.async_entries_for_device(er.async_get(self.hass), dev.id):
            if ent.domain == "binary_sensor" and not ent.disabled_by \
                    and (ent.device_class or ent.original_device_class) == "motion":
                return ent.entity_id
        return None

    def _drop_handover(self, key: tuple[str, int]) -> None:
        for unsub in self._handover.pop(key, []):
            unsub()

    def _drop_all_handovers(self) -> None:
        for key in list(self._handover):
            self._drop_handover(key)

    def _adopt(self, mac: str, n: int, rem: int) -> None:
        """Melder-Timer übernehmen: Bewegung in HA → Automationen sind zuständig; sonst nach rem s aus,
        außer vorher kommt wieder Bewegung."""
        key = (mac, n)
        self._drop_handover(key)
        bindings = (self.cfg.get(mac) or {}).get("bindings", [])
        if n >= len(bindings):
            return
        b = bindings[n]
        name = b.get("name") or f"Belegung {n + 1}"
        entity = self._motion_entity((b.get("sensor") or {}).get("id"))
        state = self.hass.states.get(entity) if entity else None
        if state is not None and state.state == "on":
            _LOGGER.info("Fallback %s/%s: Melder meldet Bewegung – HA übernimmt", mac, name)
            return
        delay = rem if rem >= 0 else int(b.get("off_after") or OFF_AFTER)
        _LOGGER.info("Fallback %s/%s: HA übernimmt den Aus-Timer (%s s)", mac, name, delay)

        async def _off(_now=None) -> None:
            self._drop_handover(key)   # auch den Bewegungs-Listener abmelden
            try:
                await self.test_action(mac, n, "off")
            except (client.ShellyError, FallbackError) as err:
                _LOGGER.warning("Fallback %s/%s: Ausschalten nach Übernahme fehlgeschlagen: %s", mac, name, err)

        unsubs = [async_call_later(self.hass, max(delay, 1), _off)]
        if entity:
            @callback
            def _moved(event: Event) -> None:
                new = event.data.get("new_state")
                if new is not None and new.state == "on":
                    _LOGGER.info("Fallback %s/%s: wieder Bewegung – Timer verworfen, Automationen übernehmen", mac, name)
                    self._drop_handover(key)

            unsubs.append(async_track_state_change_event(self.hass, [entity], _moved))
        self._handover[key] = unsubs

    async def _sync(self, mac: str) -> None:
        """Weicht das erzeugte Script vom hochgeladenen ab (neue Ziel-IP, Hue-Adresse, Vorlage), neu hochladen."""
        c = self.cfg[mac]
        try:
            _code, digest = await self.script(mac)
        except FallbackError as err:
            c["error"] = str(err)
            _LOGGER.warning("Fallback-Script für %s lässt sich nicht erzeugen: %s", mac, err)
            return
        if digest == c.get("hash"):
            return
        if self._locks.get(mac) is not None and self._locks[mac].locked():
            _LOGGER.debug("Fallback %s: Upload läuft bereits, Abgleich übersprungen", mac)
            return
        _LOGGER.info("Fallback-Script für %s wird aktualisiert (%s → %s)", mac, c.get("hash"), digest)
        try:
            await self.deploy(mac)
        except FallbackError as err:
            _LOGGER.warning("Fallback-Script für %s nicht aktualisiert: %s", mac, err)

    async def live(self, mac: str) -> dict:
        out: dict[str, Any] = {"ws_connected": None, "always": None}
        try:
            out["ws_connected"] = (await self._rpc(mac, "Ws.GetStatus") or {}).get("connected")
            try:
                kv = await self._rpc(mac, "KVS.Get", {"key": "shm_force"})
                out["always"] = (kv or {}).get("value") == "1"
            except client.ShellyError:
                out["always"] = False   # KVS.Get meldet einen Fehler, wenn der Schlüssel fehlt
            # Das Gerät ist maßgeblich: gespeicherten Wert nachziehen (sonst zeigt die Tabelle Falsches)
            c = self.cfg.get(mac)
            if c is not None and bool(c.get("always")) != out["always"]:
                c["always"] = out["always"]
                self.m._save()
        except client.ShellyError as err:
            _LOGGER.debug("Fallback-Status %s: %s", mac, err)
        except FallbackError:
            pass
        return out

    async def set_always(self, mac: str, on: bool) -> None:
        """Fallback dauerhaft aktiv: das Script übernimmt immer, unabhängig von HA (KVS »shm_force«)."""
        if on:
            await self._rpc(mac, "KVS.Set", {"key": "shm_force", "value": "1"})
        else:
            try:
                await self._rpc(mac, "KVS.Delete", {"key": "shm_force"})
            except client.ShellyError:
                pass
        # Sofort wirksam machen (das Script liest den KVS sonst nur alle 20 s)
        sid = (self.cfg.get(mac) or {}).get("script_id")
        if sid is not None:
            try:
                await self._rpc(mac, "Script.Eval", {"id": sid, "code": f"FORCE={'true' if on else 'false'}"})
            except client.ShellyError:
                pass
        if mac in self.cfg:
            self.cfg[mac]["always"] = on
            self.m._save()

    def status(self, mac: str) -> dict:
        c = self.cfg.get(mac) or {}
        return {"enabled": bool(c.get("enabled")), "bindings": c.get("bindings", []), "script_id": c.get("script_id"),
                "always_cfg": bool(c.get("always")),
                "deployed_at": c.get("deployed_at"), "last_beat": c.get("last_beat"), "error": c.get("error"),
                "warning": c.get("warning")}


def _hue_sensors(out: dict, room_of_device: dict) -> list[dict]:
    """Hue-Dimmschalter und Bewegungsmelder je Gerät, mit v1-Kennung (»/sensors/12«) für das Script."""
    v1 = {r["id"]: r.get("id_v1") for k in ("button", "motion", "light_level") for r in out.get(k, [])}
    res = []
    for dev in out.get("device", []):
        svc = dev.get("services") or []
        name = dev.get("metadata", {}).get("name") or dev["id"]
        room = room_of_device.get(dev["id"])
        label = name if not room or name.startswith(room) else f"{room} {name}"
        btn = next((v1[s["rid"]] for s in svc if s.get("rtype") == "button" and v1.get(s["rid"])), None)
        mot = next((v1[s["rid"]] for s in svc if s.get("rtype") == "motion" and v1.get(s["rid"])), None)
        light = next((v1[s["rid"]] for s in svc if s.get("rtype") == "light_level" and v1.get(s["rid"])), None)
        buttons = sum(1 for s in svc if s.get("rtype") == "button")
        if btn:
            res.append({"id": dev["id"], "kind": "button", "v1": btn, "name": label, "buttons": buttons,
                        "model": dev.get("product_data", {}).get("product_name")})
        if mot:
            res.append({"id": dev["id"], "kind": "motion", "v1": mot, "light_v1": light, "name": label,
                        "model": dev.get("product_data", {}).get("product_name")})
    return sorted(res, key=lambda x: x["name"])
