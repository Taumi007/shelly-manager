"""Gerätewechsel: Konfiguration, Namen und HA-Entitäten von einem Shelly auf einen anderen übertragen.

Bewusst ohne Home-Assistant-Import (testbar wie model.py). Arbeitet auf Sicherungen (siehe backups.py):
- config_patch(): welche Einstellungen der alten Konfiguration das neue Gerät ebenfalls kennt und die abweichen,
  gruppiert in die passenden SetConfig-Aufrufe – auch zwischen Modellen (z. B. Plus Plug S → Plug M Gen3).
- entity_plan(): welche neue Entität welche alte Entity-ID (samt Anpassungen in HA) übernimmt.
"""

from __future__ import annotations

import re
from typing import Any

# Komponenten-Präfix → RPC-Namensraum für <NS>.SetConfig
NAMESPACES = {
    "sys": "Sys", "ble": "BLE", "cloud": "Cloud", "mqtt": "MQTT", "ws": "Ws", "ui": "UI", "plugs_ui": "PLUGS_UI",
    "switch": "Switch", "input": "Input", "light": "Light", "cover": "Cover", "pm1": "PM1", "em": "EM", "em1": "EM1",
    "temperature": "Temperature", "humidity": "Humidity", "voltmeter": "Voltmeter", "smoke": "Smoke",
    "illuminance": "Illuminance", "rgb": "RGB", "rgbw": "RGBW", "cct": "CCT", "knx": "KNX", "matter": "Matter",
}
# Nicht übertragen: Netzwerkzugang (das neue Gerät ist schon im WLAN), Identität, Verbindung zu HA
SKIP_COMPONENTS = {"wifi", "eth", "bthome", "modbus", "zigbee", "sensoraddon"}
# Felder, die zur Identität des Geräts gehören oder vom Manager getrennt behandelt werden (Namen)
SKIP_PATHS = {
    ("id",), ("name",),
    ("device", "name"), ("device", "mac"), ("device", "fw_id"), ("device", "profile"),
    ("cfg_rev",), ("rpc_udp", "listen_port"),
}
# Felder je Komponente, die das Gerät selbst festlegt (z. B. Cloud-Server je Generation/Region)
COMPONENT_SKIP = {"cloud": {("server",)}}
SINGLE = re.compile(r"^[a-z_0-9]+$")
KEYED = re.compile(r"^([a-z_0-9]+):(\d+)$")


def split_key(key: str) -> tuple[str, int | None]:
    m = KEYED.match(key)
    if m:
        return m.group(1), int(m.group(2))
    return key, None


def _leaves(obj: Any, path: tuple = ()) -> dict[tuple, Any]:
    if isinstance(obj, dict):
        out: dict[tuple, Any] = {}
        for k, v in obj.items():
            out.update(_leaves(v, path + (k,)))
        return out
    return {path: obj}


def _set(tree: dict, path: tuple, value: Any) -> None:
    for k in path[:-1]:
        tree = tree.setdefault(k, {})
    tree[path[-1]] = value


def _same_kind(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return True  # optionale Felder (z. B. sntp server = null)
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return True
    return type(a) is type(b)


def config_patch(old: dict, new: dict, old_mac: str = "") -> dict:
    """→ {"calls": [{"key", "method", "params", "changes": [{"path", "old", "new"}]}], "skipped": [...], "notes": [...]}.

    old_mac: Werte, die die alte Gerätekennung enthalten (z. B. MQTT-Topic »shellyplusplugs-aabbcc…«),
    werden nicht übernommen – das neue Gerät behält seine eigene Vorgabe.
    """
    calls: list[dict] = []
    skipped: list[dict] = []
    notes: list[str] = []
    mac_l = old_mac.lower()
    for key in sorted(old or {}):
        comp, idx = split_key(key)
        if comp in SKIP_COMPONENTS:
            continue
        if key not in (new or {}):
            skipped.append({"key": key, "reason": "gibt es am neuen Gerät nicht"})
            continue
        ns = NAMESPACES.get(comp)
        if ns is None:
            skipped.append({"key": key, "reason": "unbekannte Komponente"})
            continue
        o, n = old[key] or {}, new[key] or {}
        if not isinstance(o, dict) or not isinstance(n, dict):
            continue
        lo, ln = _leaves(o), _leaves(n)
        patch: dict = {}
        changes = []
        for path, val in lo.items():
            if path in SKIP_PATHS or path in COMPONENT_SKIP.get(comp, ()) or path not in ln:
                continue
            if isinstance(val, str) and mac_l and mac_l in val.lower():
                continue
            cur = ln[path]
            if val == cur or not _same_kind(val, cur):
                continue
            if isinstance(val, list) and isinstance(cur, list) and len(val) != len(cur):
                # z. B. consumption_types: Länge folgt der Kanalzahl des neuen Geräts
                val = (val + [None] * len(cur))[:len(cur)] if all(not isinstance(x, (dict, list)) for x in val) else None
                if val is None or val == cur:
                    continue
            _set(patch, path, val)
            changes.append({"path": ".".join(map(str, path)), "old": cur, "new": val})
        if not changes:
            continue
        params: dict[str, Any] = {"config": patch}
        if idx is not None:
            params["id"] = idx
        calls.append({"key": key, "method": f"{ns}.SetConfig", "params": params, "changes": changes})
    mq = (old or {}).get("mqtt") or {}
    if mq.get("enable") and mq.get("user"):
        notes.append("MQTT-Passwort wird vom Gerät nie ausgelesen – danach die MQTT-Vorgabe anwenden oder neu eingeben.")
    if ((old or {}).get("sys") or {}).get("device", {}).get("eco_mode") is not None and "sys" not in (new or {}):
        notes.append("Systemeinstellungen konnten nicht verglichen werden (neue Konfiguration unvollständig).")
    return {"calls": calls, "skipped": skipped, "notes": notes}


def channel_names(cfg: dict) -> dict[str, str]:
    """Namen von Kanälen und Eingängen der Sicherung (Schlüssel wie »switch:0«)."""
    out = {}
    for key, val in (cfg or {}).items():
        comp, idx = split_key(key)
        if idx is not None and isinstance(val, dict) and val.get("name") and comp in (
                "switch", "light", "cover", "input", "pm1", "em", "em1", "rgb", "rgbw", "cct"):
            out[key] = val["name"]
    return out


def device_name(cfg: dict) -> str | None:
    return (((cfg or {}).get("sys") or {}).get("device") or {}).get("name")


# ── Entitäten ────────────────────────────────────────────────────────────────
def unique_suffix(unique_id: str, mac: str) -> str | None:
    """»AABBCCDDEEFF-switch:0-power« → »switch:0-power«; None, wenn die ID nicht zu dieser MAC gehört."""
    uid = unique_id or ""
    mac_u = mac.upper().replace(":", "")
    for form in (mac_u, mac_u.lower(), ":".join(mac_u[i:i + 2] for i in range(0, 12, 2)),
                 ":".join(mac_u[i:i + 2] for i in range(0, 12, 2)).lower()):
        if uid.startswith(form):
            return uid[len(form):].lstrip("-_") or "device"
    return None


# Registry-Anpassungen, die mit der Entity-ID übernommen werden (vom Nutzer gesetzt, nicht von der Integration)
OVERRIDES = ("name", "icon", "area_id", "disabled_by", "hidden_by", "labels", "aliases", "options",
             "device_class", "unit_of_measurement")


def entity_plan(old: list[dict], new: list[dict], old_mac: str, new_mac: str) -> dict:
    """old/new: Registry-Einträge {id, entity_id, unique_id, domain, …}.

    → {"moves": [{"new_entity_id", "new_id", "entity_id" (Ziel), "old_id", "overrides"}], "lost": [...], "extra": [...]}
    """
    by_suffix = {}
    for e in new:
        s = unique_suffix(e.get("unique_id", ""), new_mac)
        if s is not None:
            by_suffix[(e.get("domain"), s)] = e
    moves, lost = [], []
    used = set()
    for e in old:
        s = unique_suffix(e.get("unique_id", ""), old_mac)
        target = by_suffix.get((e.get("domain"), s)) if s is not None else None
        if target is None:
            lost.append({"entity_id": e["entity_id"], "unique_suffix": s})
            continue
        used.add(target["entity_id"])
        overrides = {k: e.get(k) for k in OVERRIDES if e.get(k) not in (None, [], {}, "") or k in ("disabled_by", "hidden_by")}
        moves.append({"new_entity_id": target["entity_id"], "new_id": target.get("id"), "entity_id": e["entity_id"],
                      "old_id": e.get("id"), "overrides": overrides})
    extra = sorted(e["entity_id"] for e in new if e["entity_id"] not in used)
    return {"moves": moves, "lost": lost, "extra": extra}


def device_map(old_devices: list[dict], new_devices: list[dict]) -> dict[str, str]:
    """Alte → neue HA-Geräte-ID (Hauptgerät und Kanal-Untergeräte, über den Kanal-Schlüssel)."""
    def by_key(devs: list[dict]) -> dict[str, str]:
        out = {}
        for d in devs:
            out[d.get("key") or "device"] = d["id"]
        return out
    o, n = by_key(old_devices), by_key(new_devices)
    return {o[k]: n[k] for k in o if k in n}
