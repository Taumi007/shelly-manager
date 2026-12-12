"""Gerätewechsel-Assistent: ein Shelly ersetzt einen anderen (gleiches oder anderes Modell), »als wäre nichts gewesen«.

Quelle: ein Gerät im Katalog (davon wird zuerst eine Sicherung angelegt) oder eine vorhandene Sicherung.
Ziel:   ein Gerät in HA, ein Fund im Netz (wird in HA eingerichtet) oder ein Bluetooth-Fund (kommt ins WLAN).

Reihenfolge – das alte Gerät verschwindet erst, wenn das neue eingerichtet ist:
  backup → couple → names → settings → scripts → remove_old → entities → references → factory_old → unifi → manager → reboot
Jeder Schritt meldet seinen Fortschritt; schlägt ein Pflichtschritt vor »remove_old« fehl, bricht der Ablauf ab.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import client, migrate
from .backups import SUB_RE, script_reliable
from .const import SHELLY

if TYPE_CHECKING:
    from .inventory import Manager

_LOGGER = logging.getLogger(__name__)
WAIT_HA = 180        # s: so lange auf das neue Gerät in HA warten
WAIT_BACK = 120      # s: so lange nach einem Neustart auf das Gerät warten
WAIT_UNIFI = 180     # s: so lange warten, bis der Controller das neue Gerät als Client kennt
FW_CHECKS = 4        # so oft nach Updates suchen – frisch eingerichtete Geräte finden sie oft erst nach einer Weile
FW_CHECK_GAP = 15    # s zwischen zwei Suchen
FW_ROUNDS = 5        # höchstens so viele Updates nacheinander (manche Geräte müssen über Zwischenversionen)
FW_STALL = 240       # s ohne Fortschritt, Neustart oder neue Version → Update gilt als nicht gestartet
FW_ROUND_TIMEOUT = 20 * 60
FW_POLL = 5
CHUNK = 1000
MANAGED_SCRIPTS = ("shelly-manager-", "shm-vd-")

STEPS = {
    "backup": "Sicherung des alten Geräts",
    "couple": "Neues Gerät koppeln und in Home Assistant einrichten",
    "firmware": "Firmware des neuen Geräts aktualisieren",
    "names": "Gerät, Kanäle und Eingänge benennen",
    "settings": "Einstellungen übernehmen",
    "scripts": "Scripts, Webhooks, Zeitpläne und KVS übernehmen",
    "remove_old": "Altes Gerät aus Home Assistant entfernen",
    "entities": "Entity-IDs, Namen, Bereiche und Labels übernehmen",
    "references": "Verweise auf Geräte-IDs umschreiben (Automationen, Dashboards …)",
    "factory_old": "Altes Gerät auf Werkseinstellungen zurücksetzen",
    "unifi": "UniFi: Name und feste IP übernehmen",
    "manager": "Fallback-Modus und virtuelle Geräte umstellen",
    "reboot": "Neues Gerät neu starten (falls nötig)",
    "cleanup": "Altes Gerät im Shelly Manager aufräumen",
}
CORE = ("backup", "couple", "names", "settings")  # schlägt einer fehl, wird nichts entfernt


class MigrationError(Exception):
    pass


def _entry(hass, mac: str):
    for entry in hass.config_entries.async_entries(SHELLY):
        if (entry.unique_id or "").replace(":", "").upper() == mac:
            return entry
    return None


class Migration:
    def __init__(self, manager: Manager) -> None:
        self.m = manager
        self.hass = manager.hass
        self.running: dict[str, dict] = {}   # op_id → Zustand
        self._cancel: set[str] = set()

    def cancel(self, op_id: str) -> bool:
        """Abbrechen: der laufende Schritt hört an der nächsten sicheren Stelle auf, die übrigen entfallen."""
        if op_id in self.running and self.running[op_id].get("state") == "running":
            self._cancel.add(op_id)
            return True
        return False

    def _check_cancel(self, ctx: dict) -> None:
        if (ctx.get("op_id") or ctx["old"]) in self._cancel:
            raise MigrationError("abgebrochen")

    # ── Ziel und Quelle beschreiben ───────────────────────────────────────────
    def _target(self, target: dict) -> dict:
        """{"mac"} oder {"flow_id"} → Beschreibung mit Zustand ha | network | bluetooth."""
        if target.get("flow_id"):
            c = next((c for c in self.m.provision.candidates() if c["flow_id"] == target["flow_id"]), None)
            if c is None:
                raise MigrationError("Bluetooth-Fund nicht mehr vorhanden")
            return {"state": "bluetooth", "mac": c["mac"], "flow_id": c["flow_id"], "name": c["name"], "model": None}
        mac = target.get("mac")
        dev = self.m.collect_one(mac or "")
        if dev is None:
            raise MigrationError("Neues Gerät nicht gefunden")
        info = (dev.get("shelly") or {}).get("info") or {}
        status = (dev.get("shelly") or {}).get("status") or {}
        upd = ((status.get("sys") or {}).get("available_updates") or {}).get("stable") or {}
        return {"state": "ha" if _entry(self.hass, mac) else "network", "mac": mac, "host": dev.get("host"),
                "fw": info.get("ver"), "fw_update": upd.get("version"),
                "name": ((dev.get("ha") or {}).get("name_by_user") or (dev.get("ha") or {}).get("name") or info.get("name") or mac),
                "model": dev.get("model") or info.get("model"), "app": info.get("app"),
                "config": (dev.get("shelly") or {}).get("config")}

    def _source(self, source: dict) -> dict:
        if source.get("backup_id"):
            b = self.m.backups.get(source["backup_id"])
            if b is None:
                raise MigrationError("Sicherung nicht gefunden")
            mac = b.get("mac")
            dev = self.m.collect_one(mac or "")
            return {"mac": mac, "backup": b, "dev": dev, "entry": _entry(self.hass, mac or "")}
        mac = source.get("mac")
        dev = self.m.collect_one(mac or "")
        if dev is None:
            raise MigrationError("Altes Gerät nicht gefunden")
        return {"mac": mac, "backup": None, "dev": dev, "entry": _entry(self.hass, mac)}

    def _reachable(self, dev: dict | None) -> bool:
        if not dev or not dev.get("host") or dev.get("sleeping"):
            return False
        ha = dev.get("ha") or {}
        return not (ha and (ha.get("available") is False or ha.get("entry_state") in ("setup_retry", "setup_error")))

    # ── Vorschau ──────────────────────────────────────────────────────────────
    async def preview(self, source: dict, target: dict) -> dict:
        src = self._source(source)
        tgt = self._target(target)
        if src["mac"] == tgt["mac"]:
            raise MigrationError("Altes und neues Gerät sind dasselbe – dafür »Sicherung einspielen« verwenden")
        b = src["backup"] or self.m.backups.latest(src["mac"]) or {}
        old_cfg = (src["backup"] or {}).get("config") or ((src["dev"] or {}).get("shelly") or {}).get("config") or b.get("config") or {}
        old_info = ((src["dev"] or {}).get("shelly") or {}).get("info") or b.get("info") or {}
        reachable = self._reachable(src["dev"])
        patch = migrate.config_patch(old_cfg, tgt.get("config") or {}, src["mac"]) if tgt.get("config") else None
        regs = (b.get("ha") or {}).get("registry_entities") or []
        if src["entry"] is not None and not src["backup"]:
            regs = self.m.backups._registry(src["mac"]).get("registry_entities") or []
        entities = None
        new_entry = _entry(self.hass, tgt["mac"])
        if new_entry is not None:
            new_regs = self._entity_list(new_entry)
            entities = migrate.entity_plan(regs, new_regs, src["mac"], tgt["mac"])
        extras = b if src["backup"] else {}
        user_scripts = [s for s in (extras.get("scripts") or []) if not str(s.get("name", "")).startswith(MANAGED_SCRIPTS)]
        uni_old = self.m.unifi.lookup(src["mac"])
        fb = (self.m.data.get("fallback") or {}).get(src["mac"])
        vds = [vd["name"] for vd in (self.m.virtual.cfg.values() if self.m.virtual else []) if src["mac"] in str(vd.get("members"))]
        steps = [
            {"id": "backup", "default": True, "fixed": True,
             "note": "vorhandene Sicherung" if src["backup"] else ("vom Gerät" if reachable else "zwischengespeicherte Konfiguration – Gerät nicht erreichbar")},
            {"id": "couple", "default": True, "fixed": True, "available": tgt["state"] != "ha",
             "note": {"bluetooth": "per Bluetooth ins WLAN, danach in HA", "network": "im Netz gefunden – wird in HA eingerichtet"}.get(tgt["state"])},
            {"id": "firmware", "default": True,
             "note": (f"{tgt.get('fw') or '?'} → {tgt['fw_update']}" if tgt.get("fw_update") else
                      f"aktuell {tgt['fw']} – sucht vor dem Übertragen noch einmal nach Updates" if tgt.get("fw") else
                      "sucht nach dem Koppeln nach Updates") + " · damit neue Einstellungen mit übertragen werden"},
            {"id": "names", "default": True, "fixed": True},
            {"id": "settings", "default": True},
            {"id": "scripts", "default": bool(src["backup"] and (user_scripts or extras.get("webhooks") or extras.get("schedules") or extras.get("kvs")))
             or (not src["backup"] and reachable),
             "available": bool(src["backup"]) or reachable,
             "note": "wird beim Sichern ausgelesen" if not src["backup"] else
             f"{len(user_scripts)} Scripts, {len(extras.get('webhooks') or [])} Webhooks, {len(extras.get('schedules') or [])} Zeitpläne, {len(extras.get('kvs') or {})} KVS-Werte"},
            {"id": "remove_old", "default": src["entry"] is not None, "available": src["entry"] is not None},
            {"id": "entities", "default": bool(regs), "available": bool(regs),
             "note": None if regs else "keine HA-Entitäten in der Sicherung"},
            {"id": "references", "default": bool(regs), "available": bool(regs)},
            {"id": "factory_old", "default": reachable, "available": reachable,
             "note": None if reachable else "altes Gerät nicht erreichbar"},
            {"id": "unifi", "default": bool(uni_old and uni_old.get("found")), "available": bool(uni_old and uni_old.get("found")),
             "note": (f"feste IP {uni_old['fixed_ip']} geht ans neue Gerät" if uni_old and uni_old.get("use_fixedip") and uni_old.get("fixed_ip")
                      else "nur Name") if uni_old and uni_old.get("found") else "nicht in UniFi"},
            {"id": "manager", "default": bool(fb or vds), "available": bool(fb or vds),
             "note": ", ".join(filter(None, ["Fallback-Modus" if fb else None, *vds])) or None},
            {"id": "reboot", "default": True},
            {"id": "cleanup", "default": True, "fixed": True,
             "note": "Katalog, Zwischenspeicher und Verlauf des alten Geräts – Sicherungen bleiben erhalten"},
        ]
        for s in steps:
            s.setdefault("available", True)
            s["label"] = STEPS[s["id"]]
        return {
            "old": {"mac": src["mac"], "name": migrate.device_name(old_cfg) or old_info.get("name") or src["mac"],
                    "model": old_info.get("model") or b.get("model"), "app": old_info.get("app"), "in_ha": src["entry"] is not None,
                    "reachable": reachable, "backup_ts": (src["backup"] or {}).get("ts"),
                    "channels": migrate.channel_names(old_cfg)},
            "new": {k: tgt.get(k) for k in ("mac", "name", "model", "app", "state", "host", "flow_id", "fw", "fw_update")},
            "settings": patch, "entities": entities, "entity_count": len(regs), "steps": steps,
            "warnings": self._warnings(old_cfg, tgt.get("config")),
        }

    def _warnings(self, old_cfg: dict, new_cfg: dict | None) -> list[str]:
        out = []
        if not new_cfg:
            return ["Die Einstellungen werden verglichen, sobald das neue Gerät gekoppelt ist."]
        old_out = sorted(k for k in old_cfg if migrate.split_key(k)[0] in ("switch", "light", "cover"))
        new_out = sorted(k for k in new_cfg if migrate.split_key(k)[0] in ("switch", "light", "cover"))
        missing = [k for k in old_out if k not in new_out]
        if missing:
            out.append(f"Das neue Gerät hat weniger Ausgänge – {', '.join(missing)} entfallen.")
        if any(k.startswith("switch:") for k in old_out) and not any(k.startswith("switch:") for k in new_out):
            out.append("Das neue Gerät hat keine Schaltausgänge (switch) – Ausgänge können nicht übernommen werden.")
        return out

    def _entity_list(self, entry) -> list[dict]:
        return [{"id": e.id, "entity_id": e.entity_id, "unique_id": e.unique_id, "domain": e.domain}
                for e in er.async_entries_for_config_entry(er.async_get(self.hass), entry.entry_id)]

    # ── Ausführen ─────────────────────────────────────────────────────────────
    def start(self, source: dict, target: dict, steps: list[str], op_id: str | None) -> list[str]:
        order = [s for s in STEPS if s in set(steps) | {"backup", "names", "cleanup"}]
        tgt = self._target(target)
        if tgt["state"] != "ha" and "couple" not in order:
            order.insert(1, "couple")
        src = self._source(source)
        for mac in (src["mac"], tgt["mac"]):
            if mac in self.m.busy:
                raise MigrationError("Eines der Geräte ist gerade beschäftigt")
        ctx = {"source": source, "target": target, "old": src["mac"], "new": tgt["mac"], "tgt": tgt, "op_id": op_id,
               "backup": src["backup"], "restart": False, "log": []}
        self.running[op_id or src["mac"]] = {"steps": order, "state": "running", "ts": time.time()}
        for mac in (src["mac"], tgt["mac"]):
            if mac:
                self.m.busy[mac] = "running"
        self.m.emit({"kind": "progress", "busy": dict(self.m.busy)})
        if src["mac"]:
            self.m.provision.hold(src["mac"])  # altes Gerät nach dem Werksreset nicht automatisch neu einrichten
        self.m._spawn(self._run(ctx, order))
        return order

    async def _run(self, ctx: dict, order: list[str]) -> None:
        op = ctx["op_id"]
        failed = None
        try:
            for step in order:
                if not failed and (op or ctx["old"]) in self._cancel:
                    failed = "abgebrochen"
                if failed:
                    self.m.emit_op(op, step, "error", f"übersprungen – {failed}")
                    continue
                self.m.emit_op(op, step, "running")
                try:
                    note = await getattr(self, f"_{step}")(ctx)
                    self.m.emit_op(op, step, "done", note)
                    ctx["log"].append({"step": step, "ok": True, "note": note})
                except Exception as err:  # noqa: BLE001 – Ergebnis pro Schritt
                    _LOGGER.warning("Gerätewechsel %s → %s, Schritt %s: %s", ctx["old"], ctx["new"], step, err)
                    self.m.emit_op(op, step, "error", str(err))
                    ctx["log"].append({"step": step, "ok": False, "note": str(err)})
                    if step in CORE or str(err) == "abgebrochen":
                        failed = "abgebrochen" if str(err) == "abgebrochen" else \
                            f"»{STEPS[step]}« fehlgeschlagen, altes Gerät bleibt unverändert"
        finally:
            for mac in (ctx["old"], ctx["new"]):
                self.m.busy.pop(mac, None)
            self.running.get(op or ctx["old"], {}).update(state="done" if not failed else "failed", log=ctx["log"])
            self._cancel.discard(op or ctx["old"])
            self.m._save()
            self.m.emit({"kind": "progress", "busy": dict(self.m.busy)})
            self.m.emit({"kind": "changed"})

    async def _rpc(self, mac: str, method: str, params: dict | None = None, host: str | None = None) -> Any:
        dev = self.m.collect_one(mac) or {}
        host = host or dev.get("host")
        if not host:
            raise MigrationError(f"{mac}: keine IP-Adresse bekannt")
        return await client.rpc(self.m.session, host, method, params, port=dev.get("port"), password=self.m.password_for(mac))

    # ── Schritte ──────────────────────────────────────────────────────────────
    async def _backup(self, ctx: dict) -> str | None:
        if ctx["backup"] is None:
            res = await self.m.backups.create(ctx["old"], "migrate", note=f"vor dem Wechsel auf {ctx['new']}")
            ctx["backup"] = self.m.backups.get(res["id"])
            return ctx["backup"].get("warning")
        return "vorhandene Sicherung verwendet"

    async def _couple(self, ctx: dict) -> str | None:
        tgt = ctx["tgt"]
        new = ctx["new"]
        if tgt["state"] == "bluetooth":
            self.m.provision.start(tgt["flow_id"])
            deadline = time.monotonic() + WAIT_HA + 60
            while time.monotonic() < deadline:
                st = self.m.provision.running.get(tgt["flow_id"], {})
                if st.get("state") == "failed":
                    raise MigrationError(st.get("error") or "Bluetooth-Einrichtung fehlgeschlagen")
                if _entry(self.hass, new) is not None:
                    break
                await asyncio.sleep(3)
            else:
                raise MigrationError("Neues Gerät ist nicht in HA aufgetaucht")
        elif tgt["state"] == "network":
            res = await self.m.reset.add_to_ha(new, restore=False)
            if res.get("need_password"):
                raise MigrationError("Das neue Gerät hat ein Gerätepasswort – bitte zuerst über »In HA einrichten« hinzufügen")
        await self._wait_ready(new, ctx)
        return None

    async def _wait_ready(self, mac: str, ctx: dict | None = None) -> dict:
        deadline = time.monotonic() + WAIT_HA
        asked = False
        while time.monotonic() < deadline:
            if ctx is not None:
                self._check_cancel(ctx)
            dev = self.m.collect_one(mac)
            if dev and dev.get("host") and dev.get("ha") and (dev.get("shelly") or {}).get("config"):
                return dev
            if not asked and dev and dev.get("host"):
                self.m.refresh("full", [mac])
                asked = True
            await asyncio.sleep(3)
        raise MigrationError("Neues Gerät ist nicht bereit (nicht in HA oder nicht erreichbar)")

    def _update_entity(self, mac: str) -> str | None:
        """Firmware-Update-Entität der Shelly-Integration (liefert Fortschritt in Prozent, wenn das Gerät ihn meldet)."""
        entry = _entry(self.hass, mac)
        if entry is None:
            return None
        ents = [e for e in er.async_entries_for_config_entry(er.async_get(self.hass), entry.entry_id) if e.domain == "update"]
        best = next((e for e in ents if (e.unique_id or "").endswith("fwupdate")), ents[0] if ents else None)
        return best.entity_id if best else None

    async def _find_update(self, ctx: dict, label: str) -> str | None:
        """Aktiv nach Updates suchen, mehrfach – frisch eingerichtete oder gerade neu gestartete Geräte brauchen etwas."""
        last_err = None
        for attempt in range(FW_CHECKS):
            self._check_cancel(ctx)
            self.m.emit_op(ctx["op_id"], "firmware", "running", f"{label}: suche nach Firmware ({attempt + 1}/{FW_CHECKS}) …")
            try:
                res = await self._rpc(ctx["new"], "Shelly.CheckForUpdate") or {}
                target = (res.get("stable") or {}).get("version")
                if target:
                    return target
                last_err = None
            except (client.ShellyError, MigrationError) as err:
                last_err = err
            if attempt < FW_CHECKS - 1:
                await asyncio.sleep(FW_CHECK_GAP)
        if last_err:
            ctx["fw_note"] = str(last_err)
        return None

    async def _run_update(self, ctx: dict, label: str, cur: str, target: str) -> str | None:
        """Update anstoßen und beobachten. → neue Version, oder None wenn es nicht startet."""
        new = ctx["new"]
        dev = self.m.collect_one(new) or {}
        host, port = dev.get("host"), dev.get("port")
        ent = self._update_entity(new)
        try:
            await self._rpc(new, "Shelly.Update", {"stage": "stable"})
        except client.ShellyError as err:
            if "nicht erreichbar" not in str(err):  # Antwort kommt bei manchen Geräten erst nach dem Download
                raise MigrationError(f"Update abgelehnt: {err}") from err
        t0 = time.monotonic()
        active = False
        last_pct = None
        while time.monotonic() - t0 < FW_ROUND_TIMEOUT:
            self._check_cancel(ctx)
            st = self.hass.states.get(ent) if ent else None
            attrs = st.attributes if st else {}
            pct = attrs.get("update_percentage")
            if pct is None and isinstance(attrs.get("in_progress"), (int, float)) and not isinstance(attrs.get("in_progress"), bool):
                pct = attrs.get("in_progress")  # ältere HA-Versionen
            data = await client.probe(self.m.session, host, port) if host else None
            ver = (data or {}).get("ver")
            if ver and ver != cur:
                return ver
            if data is None or attrs.get("in_progress") or pct is not None:
                active = True
            if pct is not None:
                last_pct = pct
            elapsed = int(time.monotonic() - t0)
            phase = ("Neustart, warte auf das Gerät" if data is None else
                     f"lädt {int(pct)} %" if pct is not None else
                     "läuft" if attrs.get("in_progress") else
                     f"lädt{f' (zuletzt {int(last_pct)} %)' if last_pct is not None else ''}" if active else "warte auf den Start")
            self.m.emit_op(ctx["op_id"], "firmware", "running",
                           f"{label}: {cur} → {target} · {phase} · {elapsed // 60}:{elapsed % 60:02d}")
            if not active and elapsed > FW_STALL:
                return None
            await asyncio.sleep(FW_POLL)
        raise MigrationError(f"{label}: keine neue Version nach {FW_ROUND_TIMEOUT // 60} Minuten")

    async def _firmware(self, ctx: dict) -> str | None:
        """Neueste stabile Firmware aufs neue Gerät, bevor Einstellungen verglichen werden – auch über Zwischenversionen."""
        new = ctx["new"]
        cur = ((await self._rpc(new, "Shelly.GetDeviceInfo")) or {}).get("ver") or "?"
        path = [cur]
        for rnd in range(1, FW_ROUNDS + 1):
            label = f"Update {rnd}"
            target = await self._find_update(ctx, label)
            if not target:
                break
            ver = await self._run_update(ctx, label, cur, target)
            if ver is None:
                # Gerät hat weder geladen noch neu gestartet – einmal neu suchen und erneut anstoßen
                self.m.emit_op(ctx["op_id"], "firmware", "running", f"{label}: startet nicht – zweiter Versuch …")
                target = await self._find_update(ctx, label) or target
                ver = await self._run_update(ctx, label, cur, target)
            if ver is None:
                raise MigrationError(f"{' → '.join(path)}: Update auf {target} startet nicht (nach {FW_STALL // 60} Minuten weder "
                                     "Download noch Neustart) – Übertragung läuft mit dieser Firmware weiter")
            path.append(ver)
            cur = ver
            ctx.pop("new_cfg", None)
            self.m.emit_op(ctx["op_id"], "firmware", "running", f"{' → '.join(path)} · warte, bis HA das Gerät wieder verbunden hat …")
            await self._wait_ready(new, ctx)
        else:
            return f"{' → '.join(path)} (nach {FW_ROUNDS} Updates aufgehört)"
        if len(path) == 1:
            return f"{cur} ist aktuell" + (f" ({ctx['fw_note']})" if ctx.get("fw_note") else "")
        return " → ".join(path)

    def _old_cfg(self, ctx: dict) -> dict:
        return (ctx["backup"] or {}).get("config") or {}

    async def _names(self, ctx: dict) -> str | None:
        new = ctx["new"]
        cfg = self._old_cfg(ctx)
        ha = (ctx["backup"] or {}).get("ha") or {}
        new_cfg = await self._rpc(new, "Shelly.GetConfig")
        ctx["new_cfg"] = new_cfg
        # Das neue Gerät wird jetzt eingerichtet – nicht mehr als »neu, noch nicht konfiguriert« anbieten
        # (auch wenn es schon vor dem Assistenten in HA war und das Koppeln entfallen ist)
        self.m.provision.dismiss(new)
        done = []
        name = migrate.device_name(cfg)
        if name:
            await self.m.set_name(new, "device", name, ha.get("area_id"))
            done.append("Gerät")
        areas = {d.get("key"): d.get("area_id") for d in ha.get("registry_devices") or []}
        for key, cname in migrate.channel_names(cfg).items():
            if key in new_cfg:
                await self.m.set_name(new, key, cname, areas.get(key))
                done.append(key)
        return ", ".join(done) or "keine Namen in der Sicherung"

    async def _settings(self, ctx: dict) -> str | None:
        new = ctx["new"]
        new_cfg = ctx.get("new_cfg") or await self._rpc(new, "Shelly.GetConfig")
        patch = migrate.config_patch(self._old_cfg(ctx), new_cfg, ctx["old"] or "")
        errors = []
        n = 0
        for call in patch["calls"]:
            try:
                res = await self._rpc(new, call["method"], call["params"]) or {}
                ctx["restart"] |= bool(res.get("restart_required"))
                n += len(call["changes"])
            except client.ShellyError as err:
                errors.append(f"{call['key']}: {err}")
        if errors and not n:
            raise MigrationError("; ".join(errors))
        bits = [f"{n} Werte in {len(patch['calls']) - len(errors)} Bereichen"]
        if errors:
            bits.append(f"nicht übernommen: {'; '.join(errors)}")
        bits.extend(patch["notes"])
        return " · ".join(bits)

    async def _scripts(self, ctx: dict) -> str | None:
        b = ctx["backup"] or {}
        new = ctx["new"]
        done, errors = [], []
        existing = {s.get("name"): s["id"] for s in ((await self._rpc(new, "Script.List")) or {}).get("scripts", [])}
        for s in b.get("scripts") or []:
            name = s.get("name") or "script"
            if name.startswith(MANAGED_SCRIPTS):
                continue  # Fallback/virtuelle Geräte überträgt der Manager selbst
            if not script_reliable(s):
                errors.append(f"Script {name}: Code in der Sicherung unvollständig – bitte von Hand übertragen "
                              "(neue Sicherung des alten Geräts anlegen, falls es noch läuft)")
                continue
            try:
                sid = existing.get(name)
                if sid is None:
                    sid = (await self._rpc(new, "Script.Create", {"name": name}))["id"]
                else:
                    try:
                        await self._rpc(new, "Script.Stop", {"id": sid})
                    except client.ShellyError:
                        pass
                code = s.get("code") or ""
                for i in range(0, max(len(code), 1), CHUNK):
                    await self._rpc(new, "Script.PutCode", {"id": sid, "code": code[i:i + CHUNK], "append": i > 0})
                await self._rpc(new, "Script.SetConfig", {"id": sid, "config": {"enable": bool(s.get("enable"))}})
                if s.get("enable"):
                    await self._rpc(new, "Script.Start", {"id": sid})
                done.append(f"Script {name}")
            except client.ShellyError as err:
                errors.append(f"Script {name}: {err}")
        for hook in b.get("webhooks") or []:
            if str(hook.get("name", "")).startswith("shm-"):
                continue
            params = {k: hook[k] for k in ("cid", "enable", "event", "name", "ssl_ca", "urls", "active_between",
                                            "condition", "repeat_period") if k in hook and hook[k] is not None}
            try:
                await self._rpc(new, "Webhook.Create", params)
                done.append(f"Webhook {hook.get('name') or hook.get('event')}")
            except client.ShellyError as err:
                errors.append(f"Webhook {hook.get('name') or hook.get('event')}: {err}")
        for job in b.get("schedules") or []:
            try:
                await self._rpc(new, "Schedule.Create", {k: job[k] for k in ("enable", "timespec", "calls") if k in job})
                done.append("Zeitplan")
            except client.ShellyError as err:
                errors.append(f"Zeitplan {job.get('timespec')}: {err}")
        for k, v in (b.get("kvs") or {}).items():
            try:
                await self._rpc(new, "KVS.Set", {"key": k, "value": v})
                done.append(f"KVS {k}")
            except client.ShellyError as err:
                errors.append(f"KVS {k}: {err}")
        if not b.get("scripts") and not b.get("webhooks") and not b.get("schedules") and not b.get("kvs"):
            return "nichts zu übertragen"
        return f"{len(done)} übertragen" + (f" · Fehler: {'; '.join(errors)}" if errors else "")

    async def _remove_old(self, ctx: dict) -> str | None:
        entry = _entry(self.hass, ctx["old"] or "")
        if entry is None:
            return "war nicht in HA"
        await self.hass.config_entries.async_remove(entry.entry_id)
        return None

    async def _entities(self, ctx: dict) -> str | None:
        b = ctx["backup"] or {}
        ha = b.get("ha") or {}
        old_regs = ha.get("registry_entities") or []
        entry = _entry(self.hass, ctx["new"])
        if entry is None:
            raise MigrationError("Neues Gerät ist nicht in HA")
        ent_reg, dev_reg = er.async_get(self.hass), dr.async_get(self.hass)
        plan = migrate.entity_plan(old_regs, self._entity_list(entry), ctx["old"] or "", ctx["new"])
        moved, conflicts = 0, []
        id_map: dict[str, str] = {}
        old_by_id = {e["entity_id"]: e for e in old_regs}
        for mv in plan["moves"]:
            target = mv["entity_id"]
            if target != mv["new_entity_id"] and ent_reg.async_get(target) is not None:
                conflicts.append(target)
                continue
            ov = mv["overrides"]
            kwargs: dict[str, Any] = {}
            if target != mv["new_entity_id"]:
                kwargs["new_entity_id"] = target
            for k in ("name", "icon", "area_id", "device_class"):
                if ov.get(k) is not None:
                    kwargs[k] = ov[k]
            if "disabled_by" in ov:
                kwargs["disabled_by"] = er.RegistryEntryDisabler(ov["disabled_by"]) if ov["disabled_by"] else None
            if "hidden_by" in ov:
                kwargs["hidden_by"] = er.RegistryEntryHider(ov["hidden_by"]) if ov["hidden_by"] else None
            if ov.get("labels"):
                kwargs["labels"] = set(ov["labels"])
            if ov.get("aliases"):
                kwargs["aliases"] = set(ov["aliases"])
            if kwargs:
                ent_reg.async_update_entity(mv["new_entity_id"], **kwargs)
            for domain, opts in (ov.get("options") or {}).items():
                ent_reg.async_update_entity_options(target, domain, opts)
            if mv.get("old_id") and mv.get("new_id"):
                id_map[mv["old_id"]] = mv["new_id"]
            moved += 1
            old_by_id.pop(target, None)
        # Geräte: Name, Bereich und Labels je Kanal übernehmen
        new_devs = []
        for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            key = None
            for dom, ident in d.identifiers:
                m = SUB_RE.search(ident) if dom == SHELLY else None
                if m and d.via_device_id:
                    key = m.group(1)
            new_devs.append({"id": d.id, "key": key})
        dmap = migrate.device_map(ha.get("registry_devices") or [], new_devs)
        old_devs = {d["id"]: d for d in ha.get("registry_devices") or []}
        for old_id, new_id in dmap.items():
            od = old_devs[old_id]
            dev_reg.async_update_device(new_id, name_by_user=od.get("name_by_user"), area_id=od.get("area_id"),
                                        labels=set(od.get("labels") or []))
        ctx["id_map"] = {**dmap, **id_map}
        note = f"{moved} Entitäten übernommen"
        if plan["lost"]:
            note += f" · ohne Gegenstück: {', '.join(x['entity_id'] for x in plan['lost'][:8])}{' …' if len(plan['lost']) > 8 else ''}"
        if conflicts:
            note += f" · ID belegt: {', '.join(conflicts[:5])}"
        return note

    async def _references(self, ctx: dict) -> str | None:
        mapping = ctx.get("id_map") or {}
        if not mapping:
            return "nichts umzuschreiben"
        plan = await self.m.refs.scan(mapping)
        fids = [f["fid"] for s in plan["sources"] if s["writable"] for f in s["findings"]]
        if not fids:
            ro = sum(len(s["findings"]) for s in plan["sources"])
            return "keine Verweise" if not ro else f"{ro} Verweise in nicht beschreibbaren Quellen – bitte prüfen"
        res = await self.m.refs.apply(mapping, fids)
        note = f"{len(fids)} Verweise umgeschrieben (Sicherung {res.get('backup_id')}, Rückgängig unter »Verweise«)"
        if res.get("remaining"):
            note += f" · {res['remaining']} übrig"
        return note

    async def _factory_old(self, ctx: dict) -> str | None:
        dev = (self.m.collect_one(ctx["old"] or "") or {})
        host = dev.get("host") or (ctx["backup"] or {}).get("host")
        if not host:
            raise MigrationError("keine IP des alten Geräts bekannt")
        await client.rpc(self.m.session, host, "Shelly.FactoryReset", port=dev.get("port"), password=self.m.password_for(ctx["old"]))
        return None

    async def _unifi(self, ctx: dict) -> str | None:
        old_u = (ctx["backup"] or {}).get("unifi") or self.m.unifi.lookup(ctx["old"] or "") or {}
        new = ctx["new"]
        notes = []
        if old_u.get("found") and ctx["old"]:
            note = await self.m.unifi.forget(ctx["old"])
            notes.append(f"alter Eintrag: {note or 'entfernt'}")
        new_u = self.m.unifi.lookup(new)
        deadline = time.monotonic() + WAIT_UNIFI
        while (not new_u or not new_u.get("found") or not new_u.get("id")) and time.monotonic() < deadline:
            # Frisch verbundene Geräte meldet der Controller erst nach einer Weile
            self._check_cancel(ctx)
            self.m.emit_op(ctx["op_id"], "unifi", "running", "warte, bis UniFi das neue Gerät kennt …")
            await asyncio.sleep(10)
            new_u = self.m.unifi.lookup(new)
        if not new_u or not new_u.get("found") or not new_u.get("id"):
            notes.append(f"neues Gerät nach {WAIT_UNIFI // 60} Minuten in UniFi noch nicht bekannt – Name später über »UniFi abgleichen«")
            return " · ".join(notes)
        rows = [r for r in self.m.rows() if r["mac"] == new]
        ops, _ = self.m.unifi.plan(rows, ["names"], self.m.fixed_range)
        ip = old_u.get("fixed_ip") if old_u.get("use_fixedip") else None
        if ip and new_u.get("network_id"):
            ops.append({"mac": new, "device": rows[0]["name"] if rows else new, "kind": "fixed_ip", "id": new_u["id"],
                        "old": new_u.get("ip") or "dynamisch", "new": ip,
                        "data": {"use_fixedip": True, "fixed_ip": ip, "network_id": new_u["network_id"]}})
            ctx["new_ip"] = ip
        res = await self.m.unifi.apply(ops)
        bad = [r for r in res if not r.get("ok")]
        notes.append(f"{len(res) - len(bad)} Änderungen" + (f", Fehler: {bad[0].get('error')}" if bad else ""))
        if ip and not bad:
            notes.append(f"feste IP {ip} (gilt nach dem Neustart)")
        return " · ".join(notes)

    async def _manager(self, ctx: dict) -> str | None:
        old, new = ctx["old"], ctx["new"]
        done = []
        fb_all = self.m.data.setdefault("fallback", {})
        if old and old in fb_all:
            cfg = fb_all.pop(old)
            cfg.update(script_id=None, hash=None)
            fb_all[new] = cfg
            if cfg.get("enabled") and cfg.get("bindings"):
                await self.m.fallback.deploy(new)
            done.append("Fallback-Modus")
        # Ziele anderer Fallback-Belegungen, die auf das alte Gerät zeigen
        for mac, cfg in fb_all.items():
            hit = False
            for bnd in cfg.get("bindings") or []:
                for t in bnd.get("targets") or []:
                    if t.get("mac") == old:
                        t["mac"] = new
                        hit = True
            if hit and cfg.get("enabled"):
                self.m._spawn(self.m.fallback.deploy(mac))
                done.append(f"Fallback-Ziel bei {mac}")
        if self.m.virtual:
            for vid, vd in list(self.m.virtual.cfg.items()):
                if old and _swap_mac(vd.get("members"), old, new):
                    if old in (vd.get("deploy") or {}):
                        vd["deploy"][new] = {}
                        vd["deploy"].pop(old, None)
                    vd.pop("webhook", None)
                    try:
                        await self.m.virtual.deploy(vid)
                    except Exception as err:  # noqa: BLE001
                        done.append(f"{vd['name']}: {err}")
                        continue
                    done.append(vd["name"])
        self.m._save()
        return ", ".join(done) or "nichts umzustellen"

    async def _cleanup(self, ctx: dict) -> str | None:
        """Altes Gerät aus Katalog, Zwischenspeicher und Verlauf nehmen (sonst »Name doppelt vergeben«).

        Ein noch laufender Einrichtungs-Fund (z. B. nach dem Werksreset per Bluetooth) bleibt bestehen –
        das zurückgesetzte Gerät soll sich als neues Gerät wieder einrichten lassen.
        """
        old, new = ctx["old"], ctx["new"]
        if not old or _entry(self.hass, old) is not None:
            return "altes Gerät ist noch in HA – nichts aufgeräumt"
        gone = []
        for key in ("discovered", "cache", "new_devices"):
            if (self.m.data.get(key) or {}).pop(old, None) is not None:
                gone.append(key)
        if (self.m.history.get("devices") or {}).pop(old, None) is not None:
            gone.append("Verlauf")
        known = self.m.data.get("known_macs")
        if isinstance(known, list):
            if old in known:
                known.remove(old)  # meldet es sich wieder, erscheint es als neues Gerät
            if new not in known:
                known.append(new)
        self.m.provision.dismiss(new)
        self.m._save()
        self.m.emit({"kind": "changed"})
        return f"entfernt: {', '.join(gone)}" if gone else "nichts übrig"

    async def _reboot(self, ctx: dict) -> str | None:
        new = ctx["new"]
        ip = ctx.get("new_ip")
        dev = self.m.collect_one(new) or {}
        if not ctx["restart"] and not (ip and ip != dev.get("host")):
            return "nicht nötig"
        await self._rpc(new, "Shelly.Reboot", {"delay_ms": 500})
        host = ip or dev.get("host")
        await asyncio.sleep(8)
        deadline = time.monotonic() + WAIT_BACK
        while time.monotonic() < deadline:
            if await client.probe(self.m.session, host, dev.get("port")):
                break
            await asyncio.sleep(3)
        else:
            raise MigrationError(f"Gerät nach dem Neustart unter {host} nicht erreichbar")
        if ip and ip != dev.get("host"):
            entry = _entry(self.hass, new)
            if entry is not None:
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, "host": ip})
                await self.hass.config_entries.async_reload(entry.entry_id)
            return f"neu gestartet, jetzt unter {ip}"
        return "neu gestartet"


def _swap_mac(obj: Any, old: str, new: str) -> bool:
    """MAC in einer verschachtelten Struktur ersetzen (Mitglieder virtueller Geräte)."""
    hit = False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "mac" and v == old:
                obj[k] = new
                hit = True
            else:
                hit |= _swap_mac(v, old, new)
    elif isinstance(obj, list):
        for v in obj:
            hit |= _swap_mac(v, old, new)
    return hit
