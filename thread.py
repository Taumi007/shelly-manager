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

from homeassistant.helpers import device_registry as dr

from . import client
from .threadnet import assess, parse_dataset, routable_ip6, same_ip, thread_alternative

if TYPE_CHECKING:
    from .inventory import Manager

_LOGGER = logging.getLogger(__name__)
SHELLY = "shelly"
FIND_TIMEOUT = 600      # s: so lange nach dem Umstellen auf die neue IPv6-Adresse warten
REACH_TIMEOUT = 300     # s: so lange nach einem Neustart warten, bis das Gerät antwortet

STEP_LABELS = {
    "firmware": {"install": "Thread-Firmware installieren", "wait": "Warten, bis das Gerät mit der neuen Firmware zurück ist"},
    "switch": {"snapshot": "WLAN-Einstellungen sichern (für »Zurück auf WLAN«)",
               "join": "Thread-Netz von HA ins Gerät schreiben und Thread einschalten",
               "reboot": "Gerät neu starten",
               "find": "Gerät im Thread-Netz finden (IPv6)",
               "host": "Shelly-Integration auf IPv6 umstellen"},
    "set_host": {"host": "Shelly-Integration auf IPv6 umstellen"},
    "commission": {"enable": "Matter im Gerät einschalten",
                   "window": "Kopplungsfenster öffnen (Neustart)",
                   "code": "Matter-Code auslesen",
                   "commission": "Über den Matter-Server koppeln",
                   "link": "Matter-Gerät in HA zuordnen"},
    "undo": {"wifi": "WLAN wieder einschalten (schaltet Thread ab)",
             "reboot": "Gerät neu starten"},
}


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

    async def _matter_by_ip(self, ips: list[str]) -> dict | None:
        """Matter-Gerät in HA, dessen Knoten eine der IPv6-Adressen des Shellys hat."""
        adapter = self._matter()
        if adapter is None or not ips:
            return None
        from homeassistant.components.matter.helpers import get_node_from_device_entry
        dev_reg = dr.async_get(self.hass)
        for dev in dev_reg.devices.values():
            if not any(i[0] == "matter" for i in dev.identifiers) or (dev.manufacturer or "").lower() != "shelly":
                continue
            try:
                node = get_node_from_device_entry(self.hass, dev)
                if node is None:
                    continue
                addrs = await asyncio.wait_for(adapter.matter_client.get_node_ip_addresses(node.node_id), 20)
            except Exception:  # noqa: BLE001 – Knoten offline
                continue
            if any(same_ip(a, b) for a in addrs for b in ips):
                return {"device_id": dev.id, "name": dev.name_by_user or dev.name, "node_id": node.node_id}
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
            if reachable and s["thread_cfg"] is None:
                sys_st = await self._try(mac, "Sys.GetStatus") or {}
                slots = await self._try(mac, "Shelly.ListAlternatives")
                s["thread_alt"] = thread_alternative(slots, sys_st.get("alt"))
            if reachable:
                s["wifi_cfg"] = await self._try(mac, "WiFi.GetConfig")
                s["matter_cfg"] = await self._try(mac, "Matter.GetConfig")
                s["matter_status"] = await self._try(mac, "Matter.GetStatus") if s["matter_cfg"] else None
        s["reachable"] = reachable
        ds = parse_dataset(await self._dataset())
        s["ha_dataset"] = ds
        s["matter_loaded"] = self._matter() is not None
        ts = s.get("thread_status") or {}
        ips = routable_ip6(ts.get("ip6"), ds.get("mesh_local_prefix")) or ([host] if host and ":" in host else [])
        s["matter_device"] = await self._matter_by_ip(ips) if s["matter_loaded"] else None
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
            **result,
        }

    async def setup_code(self, mac: str) -> dict:
        code = await self._call(mac.upper(), "Matter.GetSetupCode")
        mem = self._mem(mac.upper())
        mem["code"] = {"qr_code": code.get("qr_code"), "manual_code": code.get("manual_code"), "ts": int(time.time())}
        self.m._save()
        return mem["code"]

    # ── Abläufe ───────────────────────────────────────────────────────────────
    def start(self, mac: str, action: str, op_id: str | None, host: str | None = None) -> list[str]:
        mac = mac.upper()
        order = list(STEP_LABELS[action])
        self.m.busy[mac] = "running"
        self.m.emit({"kind": "progress", "busy": dict(self.m.busy)})
        self.m._spawn(self._run(mac, action, order, op_id, host))
        return order

    async def _run(self, mac: str, action: str, order: list[str], op_id: str | None, host: str | None) -> None:
        ctx: dict[str, Any] = {"host": host}
        try:
            for i, step in enumerate(order):
                self.m.emit_op(op_id, step, "running")
                try:
                    note = await getattr(self, f"_{action}_{step}")(mac, ctx)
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
        alt = thread_alternative(slots, sys_st.get("alt"))
        if alt is None:
            raise client.ShellyError("das Gerät bietet keine Thread-Firmware an")
        ctx["fw_before"] = (await self._call(mac, "Shelly.GetDeviceInfo")).get("ver")
        await self._call(mac, alt["method"], alt["params"])
        return f"{alt['title']}" + (f" {alt['version']}" if alt.get("version") else "")

    async def _firmware_wait(self, mac: str, ctx: dict) -> str | None:
        await asyncio.sleep(20)
        deadline = time.monotonic() + FIND_TIMEOUT
        while time.monotonic() < deadline:
            if await self._try(mac, "Thread.GetConfig") is not None:
                info = await self._try(mac, "Shelly.GetDeviceInfo") or {}
                return info.get("ver")
            await asyncio.sleep(10)
        raise client.ShellyError("Gerät ist nach dem Firmware-Wechsel nicht zurück (oder ohne Thread-Komponente)")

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
        if entry is None:
            raise client.ShellyError("Gerät ist nicht in der Shelly-Integration")
        if same_ip(entry.data.get("host"), host):
            return "schon eingetragen"
        data = await client.probe(self.m.session, host)
        if not data or (data.get("mac") or "").upper() != mac:
            raise client.ShellyError(f"unter {host} antwortet nicht dieses Gerät")
        # Der Einrichtungsablauf der Shelly-Integration erkennt das Gerät und übernimmt die neue Adresse
        result = await self.hass.config_entries.flow.async_init(SHELLY, context={"source": "user"},
                                                                data={"host": host, "port": 80})
        if result.get("type") == "form":
            self.hass.config_entries.flow.async_abort(result["flow_id"])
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
        ips = routable_ip6(ts.get("ip6"), ds.get("mesh_local_prefix")) or ([host] if host and ":" in host else [])
        for _ in range(6):
            found = await self._matter_by_ip(ips)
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
