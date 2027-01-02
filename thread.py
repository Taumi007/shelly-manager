"""Thread-Assistent: Shelly Gen4 auf Thread umstellen, per IPv6 einbinden und über den Matter-Server koppeln.

Alles läuft über RPC (nie über das Webinterface, das über Thread sehr langsam lädt):
Thread.GetConfig/SetConfig/GetStatus, Matter.GetConfig/SetConfig/GetStatus/GetSetupCode, WiFi.*.
Das Thread-Netz kommt aus HA (bevorzugter Datensatz der Thread-Integration), die Kopplung macht der Matter-Server.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr

from . import client
from .threadnet import alternatives, assess, parse_dataset, pick, routable_ip6, same_ip, thread_alternative

if TYPE_CHECKING:
    from .inventory import Manager

_LOGGER = logging.getLogger(__name__)
SHELLY = "shelly"
INSTALL_RETRY = 240     # s: startet das Gerät so lange nach dem Firmware-Befehl nicht neu, den Befehl einmal wiederholen
Z2M_BASE = "zigbee2mqtt"  # Basis-Topic von Zigbee2MQTT (Voreinstellung)
FIND_TIMEOUT = 600      # s: so lange nach dem Umstellen auf die neue IPv6-Adresse warten
REACH_TIMEOUT = 300     # s: so lange nach einem Neustart warten, bis das Gerät antwortet

STEP_LABELS = {
    "firmware": {"unzigbee": "Aus Zigbee2MQTT abmelden (ohne Sperre)",
                 "install": "Thread-Firmware installieren", "wait": "Warten, bis das Gerät mit der neuen Firmware zurück ist"},
    "switch": {"snapshot": "WLAN-Einstellungen sichern (für »Zurück auf WLAN«)",
               "join": "Thread-Netz von HA ins Gerät schreiben und Thread einschalten",
               "reboot": "Gerät neu starten",
               "find": "Gerät im Thread-Netz finden (IPv6)",
               "host": "Shelly-Integration auf IPv6 umstellen"},
    "set_host": {"host": "Adresse in der Shelly-Integration eintragen"},
    "commission": {"enable": "Matter im Gerät einschalten",
                   "window": "Kopplungsfenster öffnen (Neustart)",
                   "code": "Matter-Code auslesen",
                   "commission": "Über den Matter-Server koppeln",
                   "link": "Matter-Gerät in HA zuordnen"},
    "undo": {"wifi": "WLAN wieder einschalten (schaltet Thread ab)",
             "reboot": "Gerät neu starten"},
}
_BACK = {"check": "Ziel-Firmware und gespeichertes WLAN prüfen",
         "unmatter": "Aus dem Matter-Netz von HA entfernen",
         "unzigbee": "Aus Zigbee2MQTT abmelden (ohne Sperre)",
         "wifi": "WLAN wieder einschalten (schaltet Thread ab)",
         "reboot": "Gerät neu starten",
         "find": "Gerät im WLAN finden (IPv4)",
         "host": "Shelly-Integration auf IPv4 umstellen",
         "install": "Firmware-Variante wechseln",
         "wait": "Warten, bis das Gerät mit der neuen Firmware zurück ist"}
STEP_LABELS["to_matter"] = {**_BACK, "matter": "Matter-Kopplung prüfen bzw. neu über den Matter-Server koppeln"}
STEP_LABELS["to_zigbee"] = {**_BACK, "unmatter": "Aus dem Matter-Netz von HA entfernen (Zigbee kann kein Matter)",
                            "pair": "Zigbee einschalten, Anmeldung öffnen und im Zigbee-Netz anmelden"}
STEP_LABELS["to_zigbee"].pop("unzigbee")
STEP_LABELS["zigbee"] = {"pair": "Zigbee einschalten, Anmeldung öffnen und im Zigbee-Netz anmelden"}
BACK_TARGET = {"to_matter": "matter", "to_zigbee": "zigbee"}


class ThreadAssist:
    def __init__(self, manager: Manager) -> None:
        self.m = manager
        self.hass = manager.hass
        manager.data.setdefault("thread", {})

    # ── Hilfen ────────────────────────────────────────────────────────────────
    def _entry(self, mac: str):
        for entry in self.hass.config_entries.async_entries(SHELLY):
            if (entry.unique_id or "").replace(":", "").upper() == mac:
                return entry
        return None

    def _host(self, mac: str) -> tuple[str | None, int | None]:
        entry = self._entry(mac)
        if entry is not None and entry.data.get("host"):
            return entry.data["host"], entry.data.get("port")
        dev = self.m.collect_one(mac) or {}
        return dev.get("host"), dev.get("port")

    async def _call(self, mac: str, method: str, params: dict | None = None, host: str | None = None) -> Any:
        h, port = self._host(mac)
        return await client.rpc(self.m.session, host or h, method, params, port=port if not host else None,
                                password=self.m.password_for(mac))

    async def _try(self, mac: str, method: str, params: dict | None = None) -> Any:
        try:
            return await self._call(mac, method, params)
        except client.ShellyError:
            return None

    def _mem(self, mac: str) -> dict:
        return self.m.data["thread"].setdefault(mac, {})

    async def _dataset(self) -> str | None:
        try:
            from homeassistant.components.thread import async_get_preferred_dataset
        except ImportError:
            return None
        try:
            return await async_get_preferred_dataset(self.hass)
        except Exception:  # noqa: BLE001 – Thread-Integration nicht eingerichtet
            return None

    def _matter(self):
        if not self.hass.config_entries.async_loaded_entries("matter"):
            return None
        try:
            from homeassistant.components.matter.helpers import get_matter
            return get_matter(self.hass)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _node_has_mac(node: Any, mac: str | None) -> bool:
        """Netzwerk-Schnittstellen des Knotens (General Diagnostics 0/51/0) enthalten die MAC des Shellys."""
        if not mac:
            return False
        import base64
        want = bytes.fromhex(mac)
        try:
            ifaces = (node.node_data.attributes or {}).get("0/51/0") or []
        except AttributeError:
            return False
        for iface in ifaces if isinstance(ifaces, list) else []:
            for v in (iface.values() if isinstance(iface, dict) else []):
                if isinstance(v, str) and v:
                    try:
                        got = base64.b64decode(v, validate=True)[:6]
                        # WLAN-/Thread-Schnittstelle hat oft MAC+1 (Shelly: Geräte-MAC …0C, WLAN …0D)
                        if len(got) == 6 and got[:5] == want[:5] and abs(got[5] - want[5]) <= 2:
                            return True
                    except ValueError:
                        pass
        return False

    async def _matter_by_ip(self, ips: list[str], mac: str | None = None) -> dict | None:
        """Matter-Gerät in HA, dessen Knoten eine der Adressen (oder die MAC) des Shellys hat."""
        adapter = self._matter()
        if adapter is None or not (ips or mac):
            return None
        from homeassistant.components.matter.helpers import get_node_from_device_entry
        dev_reg = dr.async_get(self.hass)
        for dev in list(dev_reg.devices.values()):
            if not any(i[0] == "matter" for i in dev.identifiers) or (dev.manufacturer or "").lower() != "shelly":
                continue
            try:
                node = get_node_from_device_entry(self.hass, dev)
                if node is None:
                    continue
                if self._node_has_mac(node, mac):
                    return {"device_id": dev.id, "name": dev.name_by_user or dev.name, "node_id": node.node_id}
                if not ips:
                    continue
                addrs = await asyncio.wait_for(adapter.matter_client.get_node_ip_addresses(node.node_id), 20)
            except Exception:  # noqa: BLE001 – Knoten offline
                continue
            if any(same_ip(a, b) for a in addrs for b in ips):
                return {"device_id": dev.id, "name": dev.name_by_user or dev.name, "node_id": node.node_id}
        return None

    async def _find_ip6(self, mac: str) -> str | None:
        """IPv6-Adresse eines Shellys im Thread-Netz suchen, ohne dass die Shelly-Integration sie kennt:
        mDNS-Fund des Managers und die Adressen der Shelly-Knoten im Matter-Server (Gerät antwortet mit seiner MAC)."""
        cands: list[str] = []
        disc = (self.m.data.get("discovered") or {}).get(mac) or {}
        if disc.get("host") and ":" in disc["host"]:
            cands.append(disc["host"])
        adapter = self._matter()
        if adapter is not None:
            from homeassistant.components.matter.helpers import get_node_from_device_entry
            for dev in list(dr.async_get(self.hass).devices.values()):
                if not any(i[0] == "matter" for i in dev.identifiers) or (dev.manufacturer or "").lower() != "shelly":
                    continue
                try:
                    node = get_node_from_device_entry(self.hass, dev)
                    if node is None:
                        continue
                    addrs = await asyncio.wait_for(adapter.matter_client.get_node_ip_addresses(node.node_id), 20)
                except Exception:  # noqa: BLE001 – Knoten offline
                    continue
                cands.extend(a for a in addrs if ":" in a and not a.lower().startswith("fe80"))
        seen: set[str] = set()
        for ip in cands:
            if ip in seen:
                continue
            seen.add(ip)
            data = await client.probe(self.m.session, ip)
            if data and (data.get("mac") or "").upper() == mac:
                return ip
        return None

    # ── Zustand ───────────────────────────────────────────────────────────────
    async def state(self, mac: str) -> dict:
        mac = mac.upper()
        dev = self.m.collect_one(mac) or {"mac": mac}
        host, _port = self._host(mac)
        reachable = False
        s: dict[str, Any] = {"model_id": dev.get("model_id"), "entry_host": (self._entry(mac).data.get("host")
                                                                            if self._entry(mac) else None)}
        if host:
            s["thread_cfg"] = await self._try(mac, "Thread.GetConfig")
            info = await self._try(mac, "Shelly.GetDeviceInfo") if s["thread_cfg"] is None else True
            reachable = s["thread_cfg"] is not None or info is not None
            if s["thread_cfg"] is not None:
                s["thread_status"] = await self._try(mac, "Thread.GetStatus")
            if reachable:
                sys_st = await self._try(mac, "Sys.GetStatus") or {}
                slots = await self._try(mac, "Shelly.ListAlternatives")
                app = dev.get("app") or ((dev.get("cache") or {}).get("info") or {}).get("app")
                if not app:
                    app = (await self._try(mac, "Shelly.GetDeviceInfo") or {}).get("app")
                s["alts"] = alternatives(slots, sys_st.get("alt"), app)
                s["thread_alt"] = pick(s["alts"], "thread") if s["thread_cfg"] is None else None
            if reachable:
                s["wifi_cfg"] = await self._try(mac, "WiFi.GetConfig")
                s["matter_cfg"] = await self._try(mac, "Matter.GetConfig")
                s["matter_status"] = await self._try(mac, "Matter.GetStatus") if s["matter_cfg"] else None
                zc = await self._try(mac, "Zigbee.GetConfig")
                if zc is not None:
                    s["zigbee_status"] = {"enable": zc.get("enable"), **(await self._try(mac, "Zigbee.GetStatus") or {})}
        s["reachable"] = reachable
        # Nicht erreichbar (z. B. im Webinterface auf Thread umgestellt): im Thread-Netz nach dem Gerät suchen
        s["found_host"] = await self._find_ip6(mac) if not reachable else None
        ds = parse_dataset(await self._dataset())
        s["ha_dataset"] = ds
        s["matter_loaded"] = self._matter() is not None
        ts = s.get("thread_status") or {}
        ips = routable_ip6(ts.get("ip6"), ds.get("mesh_local_prefix")) or ([host] if host else [])
        s["matter_device"] = await self._matter_by_ip(ips, mac) if s["matter_loaded"] else None
        result = assess(s)
        wifi = s.get("wifi_cfg") or {}
        return {
            "mac": mac, "name": dev.get("name") or mac, "host": host, "reachable": reachable,
            "transport": "thread" if host and ":" in host else "wifi",
            "thread": {k: ts.get(k) for k in ("status", "network_name", "channel", "pan_id", "srp", "nat64_prefix")},
            "ip6": ips, "dataset": {k: ds.get(k) for k in ("network_name", "channel", "pan_id")} if ds else None,
            "matter": {"enable": (s.get("matter_cfg") or {}).get("enable"), **(s.get("matter_status") or {})},
            "matter_device": s.get("matter_device"),
            "wifi_saved": bool((wifi.get("sta") or {}).get("ssid") or self._mem(mac).get("wifi_before")),
            "has_code": bool(self._mem(mac).get("code")),
            # Rückweg von der Thread-Firmware: WLAN-Firmware mit Matter oder Zigbee-Firmware
            "back": {k: {"title": a["title"], "version": a.get("version")}
                     for k in ("matter", "zigbee") if (a := pick(s.get("alts") or [], k))},
            "zigbee_join": self._zigbee_join() is not None,
            "zigbee_joins": {k: v["label"] for k, v in self._zigbee_joins().items()},
            "zigbee_blocked": await self._z2m_blocked(mac) if "z2m" in self._zigbee_joins() else False,
            "z2m_device": self._z2m_has(mac),
            # Gerät hat schon die Zigbee-Firmware (Zigbee-Komponente vorhanden)
            "zigbee": s.get("zigbee_status"),
            "found_host": s.get("found_host"),
            **result,
        }

    async def setup_code(self, mac: str) -> dict:
        code = await self._call(mac.upper(), "Matter.GetSetupCode")
        mem = self._mem(mac.upper())
        mem["code"] = {"qr_code": code.get("qr_code"), "manual_code": code.get("manual_code"), "ts": int(time.time())}
        self.m._save()
        return mem["code"]

    # ── Abläufe ───────────────────────────────────────────────────────────────
    def start(self, mac: str, action: str, op_id: str | None, host: str | None = None,
              matter_remove: bool = True, zigbee_via: str | None = None, z2m_unblock: bool = False) -> list[str]:
        mac = mac.upper()
        order = list(STEP_LABELS[action])
        self.m.busy[mac] = "running"
        self.m.emit({"kind": "progress", "busy": dict(self.m.busy)})
        ctx: dict[str, Any] = {"host": host, "target": BACK_TARGET.get(action), "matter_remove": matter_remove,
                               "zigbee_via": zigbee_via, "z2m_unblock": z2m_unblock}
        self.m._spawn(self._run(mac, action, order, op_id, ctx))
        return order

    async def _run(self, mac: str, action: str, order: list[str], op_id: str | None, ctx: dict[str, Any]) -> None:
        prefix = "back" if action in BACK_TARGET or action == "zigbee" else action
        try:
            for i, step in enumerate(order):
                self.m.emit_op(op_id, step, "running")
                try:
                    note = await getattr(self, f"_{prefix}_{step}")(mac, ctx)
                    self.m.emit_op(op_id, step, "done", note)
                except Exception as err:  # noqa: BLE001 – Ergebnis pro Schritt
                    _LOGGER.warning("Thread-Assistent %s, %s/%s: %s", mac, action, step, err)
                    self.m.emit_op(op_id, step, "error", str(err))
                    for rest in order[i + 1:]:
                        self.m.emit_op(op_id, rest, "error", "übersprungen – vorheriger Schritt fehlgeschlagen")
                    break
        finally:
            self.m.busy.pop(mac, None)
            self.m._save()
            self.m.emit({"kind": "progress", "busy": dict(self.m.busy)})
            self.m.emit({"kind": "changed"})

    async def _reboot_and_wait(self, mac: str, host: str | None = None) -> None:
        await self._call(mac, "Shelly.Reboot", host=host)
        await asyncio.sleep(8)
        deadline = time.monotonic() + REACH_TIMEOUT
        h = host or self._host(mac)[0]
        while time.monotonic() < deadline:
            if await client.probe(self.m.session, h):
                return
            await asyncio.sleep(5)
        raise client.ShellyError("Gerät meldet sich nach dem Neustart nicht")

    # Firmware-Variante wechseln (Methoden des Webinterfaces)
    async def _firmware_install(self, mac: str, ctx: dict) -> str | None:
        sys_st = await self._call(mac, "Sys.GetStatus")
        slots = await self._try(mac, "Shelly.ListAlternatives")
        app = (await self._call(mac, "Shelly.GetDeviceInfo")).get("app")
        alt = thread_alternative(slots, sys_st.get("alt"), app)
        if alt is None:
            raise client.ShellyError("das Gerät bietet keine Thread-Firmware an")
        ctx["fw_before"] = (await self._call(mac, "Shelly.GetDeviceInfo")).get("ver")
        ctx["alt"] = alt
        return await self._install_alt(mac, ctx)

    async def _firmware_unzigbee(self, mac: str, ctx: dict) -> str | None:
        return await self._z2m_leave(mac)

    async def _firmware_wait(self, mac: str, ctx: dict) -> str | None:
        async def ready() -> str | None:
            if await self._try(mac, "Thread.GetConfig") is not None:
                return (await self._try(mac, "Shelly.GetDeviceInfo") or {}).get("ver") or "zurück"
            return None
        return await self._await_install(mac, ctx, ready, "mit Thread-Komponente")

    # ── Firmware-Variante wechseln (gemeinsam für alle Abläufe) ────────────────
    async def _install_alt(self, mac: str, ctx: dict) -> str:
        """Firmware-Variante anfordern; Antwort und Laufzeit merken, um einen Neustart zu erkennen."""
        alt = ctx["alt"]
        ctx["uptime_before"] = ((await self._try(mac, "Sys.GetStatus")) or {}).get("uptime")
        res = await self._call(mac, alt["method"], alt["params"])
        ctx["install_res"] = res
        ctx["install_at"] = time.monotonic()
        _LOGGER.info("Thread-Assistent %s: %s %s → %s", mac, alt["method"], alt["params"], res)
        return f"{alt['title']}" + (f" {alt['version']}" if alt.get("version") else "")

    async def _await_install(self, mac: str, ctx: dict, ready, what: str) -> str:
        """Warten, bis ready() etwas liefert. Startet das Gerät nach INSTALL_RETRY s nicht neu (Laufzeit wächst
        weiter), den Firmware-Befehl einmal wiederholen – so ging ein Wechsel schon einmal ins Leere."""
        await asyncio.sleep(20)
        deadline = time.monotonic() + FIND_TIMEOUT
        rebooted, retried, last_up = False, False, ctx.get("uptime_before")
        while time.monotonic() < deadline:
            if (done := await ready()) is not None:
                return done + (" (Befehl wiederholt)" if retried else "")
            up = ((await self._try(mac, "Sys.GetStatus")) or {}).get("uptime")
            if up is not None and last_up is not None and up < last_up:
                rebooted = True
            last_up = up if up is not None else last_up
            if not rebooted and not retried and up is not None and time.monotonic() - ctx["install_at"] > INSTALL_RETRY:
                _LOGGER.warning("Thread-Assistent %s: kein Neustart %d s nach dem Firmware-Befehl – wiederhole ihn",
                                mac, INSTALL_RETRY)
                await self._install_alt(mac, ctx)
                retried = True
            await asyncio.sleep(10)
        why = ("Gerät hat neu gestartet, läuft aber nicht " + what) if rebooted else \
            "Gerät hat den Befehl angenommen, aber nicht neu gestartet – Download fehlgeschlagen?"
        raise client.ShellyError(f"{why} (Antwort: {ctx.get('install_res')}). Im Webinterface unter Firmware "
                                 "lässt sich die Variante von Hand installieren")

    # Umstellen auf Thread
    async def _switch_snapshot(self, mac: str, ctx: dict) -> str | None:
        wifi = await self._call(mac, "WiFi.GetConfig")
        self._mem(mac)["wifi_before"] = wifi
        self._mem(mac)["host_before"] = self._host(mac)[0]
        if await self._try(mac, "Thread.GetConfig") is None:
            raise client.ShellyError("keine Thread-Firmware auf dem Gerät")
        return (wifi.get("sta") or {}).get("ssid")

    async def _switch_join(self, mac: str, ctx: dict) -> str | None:
        dataset = await self._dataset()
        if not dataset:
            raise client.ShellyError("HA kennt kein bevorzugtes Thread-Netz")
        res = await self._call(mac, "Thread.SetConfig", {"config": {"enable": True, "dataset": dataset}})
        ctx["restart"] = bool((res or {}).get("restart_required", True))
        return parse_dataset(dataset).get("network_name")

    async def _switch_reboot(self, mac: str, ctx: dict) -> str | None:
        if not ctx.get("restart"):
            return "nicht nötig"
        await self._call(mac, "Shelly.Reboot")
        return None

    async def _switch_find(self, mac: str, ctx: dict) -> str | None:
        old = self._mem(mac).get("host_before")
        deadline = time.monotonic() + FIND_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(10)
            host, _ = self._host(mac)
            if host and ":" in host and not same_ip(host, old):
                ctx["host"] = host
                return host  # die Shelly-Integration hat es schon selbst gefunden (mDNS über den Border Router)
            disc = (self.m.data.get("discovered") or {}).get(mac) or {}
            if disc.get("host") and ":" in disc["host"] and await client.probe(self.m.session, disc["host"]):
                ctx["host"] = disc["host"]
                return disc["host"]
        raise client.ShellyError("nicht gefunden – IPv6-Adresse aus dem Border Router/Matter eintragen (»IPv6 übernehmen«)")

    async def _switch_host(self, mac: str, ctx: dict) -> str | None:
        return await self._set_host_host(mac, ctx)

    async def _set_host_host(self, mac: str, ctx: dict) -> str | None:
        host = (ctx.get("host") or "").strip("[] ")
        if not host:
            raise client.ShellyError("keine Adresse angegeben")
        entry = self._entry(mac)
        if entry is not None and same_ip(entry.data.get("host"), host):
            return "schon eingetragen"
        data = await client.probe(self.m.session, host)
        if not data or (data.get("mac") or "").upper() != mac:
            raise client.ShellyError(f"unter {host} antwortet nicht dieses Gerät")
        flow = self.hass.config_entries.flow
        if entry is None:
            # Nicht (mehr) in der Shelly-Integration, z. B. beim Einbinden über Matter entfernt: neu anlegen
            result = await flow.async_init(SHELLY, context={"source": "user"}, data=None)
            if result.get("type") == "form":
                result = await flow.async_configure(result["flow_id"], {"host": host, "port": 80})
            if result.get("type") == "form":
                flow.async_abort(result["flow_id"])
                raise client.ShellyError("Shelly-Integration lehnt die Adresse ab: " + ", ".join((result.get("errors") or {}).values()))
            if result.get("type") != "create_entry":
                raise client.ShellyError(f"Shelly-Integration: {result.get('reason') or result.get('type')}")
            return f"{host} (neu angelegt)"
        # Offizieller Weg: der Ablauf »Neu konfigurieren« der Shelly-Integration (prüft das Gerät, lädt den Eintrag neu).
        # Der Einrichtungsablauf (source user) scheitert bei Geräten, deren Eintrag gerade nicht geladen ist.
        result = await flow.async_init(SHELLY, context={"source": "reconfigure", "entry_id": entry.entry_id})
        if result.get("type") == "form":
            result = await flow.async_configure(result["flow_id"], {"host": host, "port": entry.data.get("port") or 80})
        if result.get("type") == "form":
            flow.async_abort(result["flow_id"])
            raise client.ShellyError("Shelly-Integration lehnt die Adresse ab: " + ", ".join((result.get("errors") or {}).values()))
        if result.get("type") == "abort" and result.get("reason") not in ("reconfigure_successful", "already_configured"):
            raise client.ShellyError(f"Shelly-Integration: {result.get('reason')}")
        for _ in range(10):
            if same_ip(entry.data.get("host"), host):
                return host
            await asyncio.sleep(1)
        raise client.ShellyError("Shelly-Integration hat die Adresse nicht übernommen")

    # Matter-Kopplung
    async def _commission_enable(self, mac: str, ctx: dict) -> str | None:
        cfg = await self._call(mac, "Matter.GetConfig")
        if cfg.get("enable"):
            return "war schon an"
        res = await self._call(mac, "Matter.SetConfig", {"config": {"enable": True}})
        ctx["restart"] = bool((res or {}).get("restart_required"))
        return None

    async def _commission_window(self, mac: str, ctx: dict) -> str | None:
        st = await self._call(mac, "Matter.GetStatus")
        if st.get("commissionable") and not ctx.get("restart"):
            return "offen"
        await self._reboot_and_wait(mac)
        return None

    async def _commission_code(self, mac: str, ctx: dict) -> str | None:
        ctx["code"] = await self.setup_code(mac)
        return None

    async def _commission_commission(self, mac: str, ctx: dict) -> str | None:
        adapter = self._matter()
        if adapter is None:
            raise client.ShellyError("Matter-Integration nicht geladen")
        code = ctx["code"]["manual_code"]
        node = await adapter.matter_client.commission_with_code(code, network_only=True)
        ctx["node_id"] = getattr(node, "node_id", None)
        return f"Knoten {ctx['node_id']}"

    async def _commission_link(self, mac: str, ctx: dict) -> str | None:
        ds = parse_dataset(await self._dataset())
        ts = await self._try(mac, "Thread.GetStatus") or {}
        host = self._host(mac)[0]
        ips = routable_ip6(ts.get("ip6"), ds.get("mesh_local_prefix")) or ([host] if host else [])
        for _ in range(6):
            found = await self._matter_by_ip(ips, mac)
            if found:
                self._mem(mac)["matter_device"] = found["device_id"]
                return found["name"]
            await asyncio.sleep(5)
        return "Matter-Gerät noch nicht gefunden – erscheint gleich in der Matter-Integration"

    # Zurück auf WLAN
    async def _undo_wifi(self, mac: str, ctx: dict) -> str | None:
        before = self._mem(mac).get("wifi_before") or {}
        sta = before.get("sta") or {}
        if not sta.get("ssid"):
            cur = await self._call(mac, "WiFi.GetConfig")
            if not (cur.get("sta") or {}).get("ssid"):
                raise client.ShellyError("kein gespeichertes WLAN im Gerät – erst im Webinterface eintragen")
        await self._call(mac, "WiFi.SetConfig", {"config": {"sta": {"enable": True}}})
        return sta.get("ssid")

    async def _undo_reboot(self, mac: str, ctx: dict) -> str | None:
        await self._call(mac, "Shelly.Reboot")
        return "die Shelly-Integration findet das Gerät per mDNS wieder unter IPv4"

    # ── Zurück zu Matter (WLAN-Firmware) oder Zigbee ──────────────────────────
    # Reihenfolge: erst aus Matter lösen (solange das Gerät noch über Thread erreichbar ist), dann WLAN an,
    # Neustart, Gerät per IPv4 finden – und erst dann die Firmware wechseln: der Download läuft so über
    # WLAN statt über das langsame Thread.
    def _zigbee_joins(self) -> dict[str, dict]:
        """Wo sich ein Zigbee-Gerät anmelden kann: Hue Bridge, ZHA, Zigbee2MQTT (Permit-join-Schalter)."""
        out: dict[str, dict] = {}
        bridge = self.m.fallback.hue_bridge() if self.m.fallback else None
        if bridge:
            out["hue"] = {"label": f"Hue Bridge ({bridge['title']})"}
        if self.hass.config_entries.async_loaded_entries("zha"):
            out["zha"] = {"label": "ZHA", "service": ("zha", "permit", {"duration": 254})}
        from homeassistant.helpers import entity_registry as er
        for ent in er.async_get(self.hass).entities.values():
            if ent.platform == "mqtt" and ent.domain == "switch" and ent.entity_id.endswith("_permit_join"):
                out["z2m"] = {"label": "Zigbee2MQTT", "service": ("switch", "turn_on", {"entity_id": ent.entity_id})}
                break
        return out

    def _zigbee_join(self):  # für state(): gibt es überhaupt ein Ziel?
        return next(iter(self._zigbee_joins()), None)

    async def _hue(self, method: str, path: str, body: dict | None = None) -> Any:
        """CLIP v2 der Hue Bridge (Adresse und Schlüssel wie im Fallback-Modus)."""
        import aiohttp
        bridge = self.m.fallback.hue_bridge()
        if bridge is None:
            raise client.ShellyError("Hue-Integration nicht geladen")
        url = f"https://{bridge['host']}/clip/v2/resource/{path}"
        try:
            async with self.m.session.request(method, url, json=body, ssl=False,
                                              headers={"hue-application-key": bridge["key"]},
                                              timeout=aiohttp.ClientTimeout(total=15)) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            raise client.ShellyError(f"Hue Bridge nicht erreichbar: {err}") from err
        if data.get("errors"):
            raise client.ShellyError("Hue Bridge: " + "; ".join(e.get("description", "") for e in data["errors"]))
        return data.get("data") or []

    async def hue_shellys(self) -> list[dict]:
        """Shelly-Geräte, die an der Hue Bridge angemeldet sind (Zigbee)."""
        devices = await self._hue("GET", "device")
        zc = {z["owner"]["rid"]: z for z in await self._hue("GET", "zigbee_connectivity") if z.get("owner")}
        out = []
        for d in devices:
            pd = d.get("product_data") or {}
            if "shelly" not in f"{pd.get('manufacturer_name', '')} {pd.get('product_name', '')} {pd.get('model_id', '')}".lower():
                continue
            z = zc.get(d["id"]) or {}
            out.append({"id": d["id"], "name": (d.get("metadata") or {}).get("name"), "model": pd.get("model_id"),
                        "product": pd.get("product_name"), "manufacturer": pd.get("manufacturer_name"),
                        "sw": pd.get("software_version"), "zigbee_status": z.get("status"), "mac": z.get("mac_address"),
                        "services": sorted({sv.get("rtype") for sv in d.get("services") or []})})
        return out

    async def _open_join(self, via: str) -> str:
        joins = self._zigbee_joins()
        if via not in joins:
            raise client.ShellyError(f"{via}: nicht verfügbar")
        if via == "hue":
            disc = await self._hue("GET", "zigbee_device_discovery")
            if not disc:
                raise client.ShellyError("Hue Bridge bietet keine Gerätesuche an")
            await self._hue("PUT", f"zigbee_device_discovery/{disc[0]['id']}", {"action": {"action_type": "search"}})
        else:
            dom, svc, data = joins[via]["service"]
            await self.hass.services.async_call(dom, svc, data, blocking=True)
        return joins[via]["label"]

    def _ipv4_candidates(self, mac: str) -> list[str]:
        """Wo das Gerät im WLAN sein könnte: mDNS-Fund des Managers und UniFi (kennt die IP oft schneller)."""
        out = []
        disc = (self.m.data.get("discovered") or {}).get(mac) or {}
        uni = self.m.unifi.lookup(mac) or {}
        for ip in (disc.get("host"), uni.get("ip") if uni.get("connected", True) else None):
            if ip and not client.is_ipv6(ip) and ip not in out:
                out.append(ip)
        return out

    async def _find_ipv4(self, mac: str) -> str | None:
        for ip in self._ipv4_candidates(mac):
            data = await client.probe(self.m.session, ip)
            if data and (data.get("mac") or "").upper() == mac:
                return ip
        return None

    # ── Zigbee2MQTT ───────────────────────────────────────────────────────────
    @staticmethod
    def _ieee(mac: str) -> str:
        """Zigbee-Kennung eines Shellys: MAC mit »fffe« in der Mitte (AABBCC|DDEEFF → 0xaabbccfffeddeeff)."""
        return "0x" + (mac[:6] + "fffe" + mac[6:]).lower()

    def _z2m_has(self, mac: str) -> bool:
        ident = ("mqtt", f"zigbee2mqtt_{self._ieee(mac)}")
        # über die MQTT-Einträge suchen – async_get_device(identifiers=…) ist veraltet
        devreg = dr.async_get(self.hass)
        return any(ident in d.identifiers for e in self.hass.config_entries.async_entries("mqtt")
                   for d in dr.async_entries_for_config_entry(devreg, e.entry_id))

    async def _z2m_request(self, topic: str, payload: dict, timeout: float = 15) -> dict:
        """bridge/request/<topic> senden und auf bridge/response/<topic> warten."""
        import json
        from homeassistant.components import mqtt
        tid = f"sm{time.monotonic_ns()}"
        fut: asyncio.Future = self.hass.loop.create_future()

        @callback
        def got(msg) -> None:
            try:
                data = json.loads(msg.payload)
            except ValueError:
                return
            if data.get("transaction") == tid and not fut.done():
                fut.set_result(data)
        unsub = await mqtt.async_subscribe(self.hass, f"{Z2M_BASE}/bridge/response/{topic}", got)
        try:
            await mqtt.async_publish(self.hass, f"{Z2M_BASE}/bridge/request/{topic}", json.dumps({**payload, "transaction": tid}))
            res = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as err:
            raise client.ShellyError(f"Zigbee2MQTT antwortet nicht ({topic})") from err
        finally:
            unsub()
        if res.get("status") != "ok":
            raise client.ShellyError(f"Zigbee2MQTT: {res.get('error') or res}")
        return res.get("data") or {}

    async def _z2m_info(self) -> dict | None:
        """bridge/info (retained) – enthält die Einstellungen, also auch die Sperrliste."""
        import json
        from homeassistant.components import mqtt
        if not self.hass.config_entries.async_loaded_entries("mqtt"):
            return None
        fut: asyncio.Future = self.hass.loop.create_future()

        @callback
        def got(msg) -> None:
            if not fut.done():
                try:
                    fut.set_result(json.loads(msg.payload))
                except ValueError:
                    fut.set_result(None)
        unsub = await mqtt.async_subscribe(self.hass, f"{Z2M_BASE}/bridge/info", got)
        try:
            return await asyncio.wait_for(fut, 3)
        except asyncio.TimeoutError:
            return None
        finally:
            unsub()

    async def _z2m_blocked(self, mac: str) -> bool:
        info = await self._z2m_info() or {}
        return self._ieee(mac) in ((info.get("config") or {}).get("blocklist") or [])

    async def _z2m_unblock(self, mac: str) -> str:
        """Gerät von der Sperrliste nehmen; Zigbee2MQTT übernimmt das erst nach einem Neustart."""
        info = await self._z2m_info() or {}
        ieee = self._ieee(mac)
        rest = [x for x in ((info.get("config") or {}).get("blocklist") or []) if x != ieee]
        data = await self._z2m_request("options", {"options": {"blocklist": rest}})
        if data.get("restart_required", True):
            await self._z2m_request("restart", {}, timeout=10)
            await asyncio.sleep(40)  # Zigbee2MQTT startet neu
            return "von der Sperrliste genommen, Zigbee2MQTT neu gestartet"
        return "von der Sperrliste genommen"

    async def _z2m_leave(self, mac: str) -> str:
        """Vor dem Wechsel weg von Zigbee: aus Zigbee2MQTT abmelden, ohne zu sperren (sonst klappt ein späteres
        erneutes Anmelden nicht)."""
        if not self._z2m_has(mac):
            return "nicht in Zigbee2MQTT – nichts zu tun"
        ieee = self._ieee(mac)
        try:
            await self._z2m_request("device/remove", {"id": ieee, "block": False, "force": False}, timeout=30)
            return f"{ieee} abgemeldet"
        except client.ShellyError:
            await self._z2m_request("device/remove", {"id": ieee, "block": False, "force": True}, timeout=30)
            return f"{ieee} entfernt (erzwungen – Gerät hat nicht geantwortet)"

    async def _back_check(self, mac: str, ctx: dict) -> str | None:
        host = self._host(mac)[0]
        ctx["old_host"] = host
        ctx["was_thread"] = client.is_ipv6(host)
        if ctx["was_thread"] and await self._try(mac, "Shelly.GetDeviceInfo") is None:
            # Über Thread nicht erreichbar – ist es schon im WLAN (z. B. nach einem abgebrochenen Lauf)?
            ip = await self._find_ipv4(mac)
            if ip is None:
                raise client.ShellyError("Gerät weder über Thread noch im WLAN erreichbar")
            ctx["host"] = ip
            await self._set_host_host(mac, ctx)
            ctx["was_thread"] = False
        sys_st = await self._call(mac, "Sys.GetStatus")
        slots = await self._try(mac, "Shelly.ListAlternatives")
        app = (await self._call(mac, "Shelly.GetDeviceInfo")).get("app")
        alt = pick(alternatives(slots, sys_st.get("alt"), app), ctx["target"])
        if alt is None:
            raise client.ShellyError(f"das Gerät bietet keine {ctx['target'].capitalize()}-Firmware an")
        ctx["alt"] = alt
        if ctx["target"] == "zigbee" and (ctx.get("zigbee_via") or self._zigbee_join()) == "hue":
            try:  # was schon an der Bridge hängt, um das neue Gerät danach zu erkennen
                ctx["hue_before"] = [d["id"] for d in await self.hue_shellys()]
            except client.ShellyError:
                pass
        if ctx["was_thread"]:
            wifi = await self._call(mac, "WiFi.GetConfig")
            if not (wifi.get("sta") or {}).get("ssid") and not (wifi.get("sta1") or {}).get("ssid"):
                raise client.ShellyError("kein WLAN im Gerät gespeichert – ohne WLAN wäre es danach nicht mehr erreichbar")
        return f"{alt['title']}" + (f" {alt['version']}" if alt.get("version") else "")

    async def _back_unmatter(self, mac: str, ctx: dict) -> str | None:
        adapter = self._matter()
        if adapter is None:
            return "Matter-Integration nicht geladen – nichts zu tun"
        host = self._host(mac)[0]
        ts = await self._try(mac, "Thread.GetStatus") or {}
        ds = parse_dataset(await self._dataset())
        ips = routable_ip6(ts.get("ip6"), ds.get("mesh_local_prefix")) or ([host] if host else [])
        found = await self._matter_by_ip(ips, mac)
        if ctx["target"] == "matter" and not ctx.get("matter_remove"):
            ctx["matter_old"] = found
            return "bleibt – wird nach dem Wechsel geprüft"
        if not found:
            return "kein zugehöriges Matter-Gerät in HA gefunden"
        # Der Matter-Server meldet das Gerät aus seinem Netz ab (RemoveFabric) und entfernt es aus HA
        await adapter.matter_client.remove_node(found["node_id"])
        self._mem(mac).pop("matter_device", None)
        ctx["matter_removed"] = found
        left = (await self._try(mac, "Matter.GetStatus") or {}).get("num_fabrics")
        return f"{found['name']} (Knoten {found['node_id']})" + (f" – noch in {left} anderen Matter-Netz(en)" if left else "")

    async def _back_wifi(self, mac: str, ctx: dict) -> str | None:
        if not ctx["was_thread"]:
            return "nicht nötig – schon im WLAN"
        await self._call(mac, "WiFi.SetConfig", {"config": {"sta": {"enable": True}}})
        return None

    async def _back_reboot(self, mac: str, ctx: dict) -> str | None:
        if not ctx["was_thread"]:
            return "nicht nötig"
        try:
            await self._call(mac, "Shelly.Reboot")
        except client.ShellyError:
            pass  # die Antwort geht beim Neustart manchmal verloren
        return None

    async def _back_find(self, mac: str, ctx: dict) -> str | None:
        if not ctx["was_thread"]:
            return "nicht nötig"
        deadline = time.monotonic() + FIND_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(10)
            host, _ = self._host(mac)
            if host and not client.is_ipv6(host) and not same_ip(host, ctx["old_host"]):
                ctx["host"] = host
                return host  # die Shelly-Integration hat es per mDNS schon selbst gefunden
            if ip := await self._find_ipv4(mac):
                ctx["host"] = ip
                return ip
        raise client.ShellyError("im WLAN nicht gefunden – stimmt das gespeicherte WLAN? Notfalls Taste am Gerät "
                                 "lange drücken (Werkseinstellungen) und neu einrichten")

    async def _back_host(self, mac: str, ctx: dict) -> str | None:
        if not ctx["was_thread"]:
            return "nicht nötig"
        return await self._set_host_host(mac, ctx)

    async def _back_install(self, mac: str, ctx: dict) -> str | None:
        return await self._install_alt(mac, ctx)

    async def _back_unzigbee(self, mac: str, ctx: dict) -> str | None:
        return await self._z2m_leave(mac)

    async def _back_wait(self, mac: str, ctx: dict) -> str | None:
        app = ctx["alt"]["app"]

        async def ready() -> str | None:
            info = await self._try(mac, "Shelly.GetDeviceInfo") or {}
            return f"{app} {info.get('ver') or ''}".strip() if info.get("app") == app else None
        return await self._await_install(mac, ctx, ready, f"mit {app}")

    async def _back_matter(self, mac: str, ctx: dict) -> str | None:
        st = await self._call(mac, "Matter.GetStatus")
        if st.get("num_fabrics") and not ctx.get("matter_removed"):
            return f"Kopplung erhalten ({st['num_fabrics']} Matter-Netz(e))"
        adapter = self._matter()
        if adapter is None:
            return "Matter-Integration nicht geladen – Kopplung entfällt"
        # Kopplung ging verloren oder wurde entfernt: neu über WLAN koppeln (gleiche Schritte wie »In Matter einbinden«)
        if ctx.get("matter_old"):
            try:  # der alte Knoten ist tot – aus HA entfernen, sonst bleibt ein Geistergerät
                await adapter.matter_client.remove_node(ctx["matter_old"]["node_id"])
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("alten Matter-Knoten entfernen: %s", err)
        await self._commission_enable(mac, ctx)
        await self._commission_window(mac, ctx)
        await self._commission_code(mac, ctx)
        try:
            return await self._commission_commission(mac, ctx)
        except Exception as err:  # noqa: BLE001
            # Matter über WLAN findet Geräte nur per mDNS (_matterc._udp zum Koppeln, _matter._tcp im Betrieb) –
            # über Thread übernimmt das der Border Router. Ohne mDNS im Gerätenetz klappt die Kopplung nicht.
            raise client.ShellyError(f"{err} – Matter über WLAN braucht mDNS zwischen HA und dem Gerät. Das Gerät läuft "
                                     "trotzdem normal über die Shelly-Integration") from err

    async def _back_pair(self, mac: str, ctx: dict) -> str | None:
        # Reihenfolge: erst Zigbee im Gerät an (ggf. Neustart), dann die Anmeldung öffnen, dann suchen lassen –
        # sonst ist das Suchfenster (Hue: ca. 1 min) schon zu, wenn das Gerät sucht.
        notes = []
        cfg = await self._call(mac, "Zigbee.GetConfig")
        if not cfg.get("enable"):
            res = await self._call(mac, "Zigbee.SetConfig", {"config": {"enable": True}})
            notes.append("Zigbee eingeschaltet")
            if (res or {}).get("restart_required"):
                await self._reboot_and_wait(mac)
        via = ctx.get("zigbee_via") or self._zigbee_join()
        if via == "z2m" and await self._z2m_blocked(mac):
            if not ctx.get("z2m_unblock"):
                raise client.ShellyError(f"{self._ieee(mac)} steht auf der Sperrliste von Zigbee2MQTT – im Dialog "
                                         "»von der Sperrliste nehmen« wählen")
            notes.append(await self._z2m_unblock(mac))
        if via and via != "none":
            notes.append("Anmeldung offen: " + await self._open_join(via))
        else:
            notes.append("kein Zigbee-Netz gewählt – Anmeldung selbst öffnen")
        await self._try(mac, "Zigbee.StartNetworkSteering")
        state = None
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            await asyncio.sleep(5)
            st = await self._try(mac, "Zigbee.GetStatus") or {}
            state = st.get("network_state")
            if state == "joined":
                break
        notes.append(f"Zigbee: {state or 'unbekannt'}")
        if via == "hue" and state == "joined":
            await asyncio.sleep(10)
            found = [d for d in await self.hue_shellys() if not ctx.get("hue_before") or d["id"] not in ctx["hue_before"]]
            notes.append("an der Hue Bridge: " + (", ".join(f"{d['name']} ({d['model']})" for d in found) or "noch nicht sichtbar"))
        if state != "joined":
            raise client.ShellyError("; ".join(notes) + " – nicht angemeldet")
        return "; ".join(notes) + " – WLAN bleibt an"
