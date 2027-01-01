"""Thread-Hilfen ohne Home-Assistant-Abhängigkeit: Datensatz lesen, Zustand eines Shellys bewerten.

Grundlage: Shelly-API (Thread, Matter, RPC over Thread) ab Firmware 2.3.0-beta2.
"""

from __future__ import annotations

import ipaddress
from typing import Any

# Gen4-Modelle mit Thread-Firmware (Shelly-Changelog 2.3.0-beta2; Modellkennungen wie in aioshelly)
THREAD_MODELS = {
    "S4SW-001X16EU": "1 Gen4", "S4SW-0A1X1EUL": "1L Gen4", "S4SW-001X8EU": "1 Mini Gen4",
    "S4SW-001P16EU": "1PM Gen4", "S4SW-001P8EU": "1PM Mini Gen4", "S4SW-0A2X4EUL": "2L Gen4",
    "S4PL-00116US": "Plug US Gen4", "S4PL-00416EU": "Power Strip Gen4",
}
CONNECTED = ("child", "router", "leader")


def variant(app: str | None, title: str | None = "") -> str | None:
    """Firmware-Variante erkennen – wie das Webinterface (App-Endung TH/ZB, sonst Text)."""
    app, title = app or "", title or ""
    if "thread" in title.lower() or app.endswith("TH"):
        return "thread"
    if "zigbee" in title.lower() or app.endswith("ZB"):
        return "zigbee"
    if "matter" in title.lower():
        return "matter"
    return None


def alternatives(slots: dict | None, alt: dict | None, current: str | None = None) -> list[dict]:
    """Andere Firmware-Varianten des Geräts – so ausgewählt wie im Webinterface.

    slots: Shelly.ListAlternatives ({app: titel}, schon im Flash), alt: sys.alt (herunterladbar, je Stufe).
    Die laufende Variante (current = DeviceInfo.app) fehlt im Ergebnis. Steht eine Variante in sys.alt, nimmt das
    Webinterface Shelly.InstallAlt {app, stage} (neueste Version); nur wenn sie allein im Flash liegt,
    Shelly.SetAlternative {name}. Beide stehen nicht in der API-Doku.
    Je Eintrag {"app", "title", "variant", "method", "params", "version"}.
    """
    cur = (current or "").lower()
    out: dict[str, dict] = {}
    for app, title in (slots or {}).items():
        if app.lower() == cur:
            continue
        title = title if isinstance(title, str) else ""
        out[app] = {"app": app, "title": title or app, "variant": variant(app, title),
                    "method": "Shelly.SetAlternative", "params": {"name": app}, "version": None}
    for app, info in (alt or {}).items():
        if app.lower() == cur:
            continue
        info = info or {}
        stage = "stable" if (info.get("stable") or {}).get("version") else \
            "beta" if (info.get("beta") or {}).get("version") else None
        if stage:
            out[app] = {"app": app, "title": info.get("name") or (out.get(app) or {}).get("title") or app,
                        "variant": variant(app, f"{info.get('name', '')} {info.get('desc', '')}"),
                        "method": "Shelly.InstallAlt", "params": {"app": app, "stage": stage},
                        "version": (info.get(stage) or {}).get("version")}
    return list(out.values())


def pick(alts: list[dict], kind: str) -> dict | None:
    """Variante »thread«, »zigbee« oder »matter« (WLAN-Firmware mit Matter) aus alternatives()."""
    return next((a for a in alts if a["variant"] == kind), None)


def thread_alternative(slots: dict | None, alt: dict | None, current: str | None = None) -> dict | None:
    """Thread-Variante (siehe alternatives()) oder None."""
    return pick(alternatives(slots, alt, current), "thread")


def parse_dataset(tlv_hex: str | None) -> dict[str, Any]:
    """Aktiven Thread-Datensatz (TLV, hex) lesen – ohne den Netzwerkschlüssel herauszugeben."""
    out: dict[str, Any] = {}
    if not tlv_hex:
        return out
    try:
        raw = bytes.fromhex(tlv_hex)
    except ValueError:
        return out
    i = 0
    while i + 2 <= len(raw):
        typ, length = raw[i], raw[i + 1]
        val = raw[i + 2:i + 2 + length]
        i += 2 + length
        if typ == 0 and len(val) == 3:
            out["channel"] = int.from_bytes(val[1:], "big")
        elif typ == 1 and len(val) == 2:
            out["pan_id"] = int.from_bytes(val, "big")
        elif typ == 2:
            out["ext_pan_id"] = val.hex()
        elif typ == 3:
            out["network_name"] = val.decode("utf-8", "replace")
        elif typ == 7 and len(val) == 8:
            out["mesh_local_prefix"] = str(ipaddress.IPv6Network((val + bytes(8), 64)))
        elif typ == 5:
            out["has_key"] = len(val) == 16
    return out


def routable_ip6(addrs: list[str] | None, mesh_local_prefix: str | None = None) -> list[str]:
    """IPv6-Adressen, über die HA das Gerät erreicht: ohne link-lokal, ohne Mesh-Local (nur im Thread-Netz)."""
    out = []
    mlp = ipaddress.IPv6Network(mesh_local_prefix) if mesh_local_prefix else None
    for a in addrs or []:
        try:
            ip = ipaddress.IPv6Address(a.split("%")[0])
        except ValueError:
            continue
        if ip.is_link_local or ip.is_multicast or (mlp and ip in mlp):
            continue
        out.append(str(ip))
    return out


def same_ip(a: str | None, b: str | None) -> bool:
    try:
        return ipaddress.ip_address((a or "").strip("[]")) == ipaddress.ip_address((b or "").strip("[]"))
    except ValueError:
        return False


def assess(s: dict[str, Any]) -> dict[str, Any]:
    """Schritte des Assistenten aus dem gesammelten Zustand ableiten.

    s: model_id, host, reachable, thread_cfg, thread_status, wifi_cfg, matter_cfg, matter_status,
       ha_dataset (parse_dataset), has_code, matter_device, matter_loaded, entry_host
    """
    ts = s.get("thread_status") or {}
    tc = s.get("thread_cfg")
    ds = s.get("ha_dataset") or {}
    mst = s.get("matter_status") or {}
    on_thread = ts.get("status") in CONNECTED
    has_fw = tc is not None
    same_net = bool(ds) and on_thread and ds.get("network_name") == ts.get("network_name") \
        and (ds.get("pan_id") in (None, ts.get("pan_id")))
    steps = []

    def step(sid: str, state: str, text: str, action: str | None = None) -> None:
        steps.append({"id": sid, "state": state, "text": text, "action": action})

    if s.get("model_id") not in THREAD_MODELS and not has_fw:
        step("model", "blocked", "Dieses Modell hat (noch) keine Thread-Firmware")
        return {"steps": steps, "on_thread": False, "ready": False}
    step("model", "done", f"Modell mit Thread-Firmware ({THREAD_MODELS.get(s.get('model_id'), s.get('model_id'))})")
    if not s.get("reachable"):
        if s.get("found_host"):
            step("reach", "todo", f"Unter der bisherigen Adresse nicht erreichbar, aber im Thread-Netz gefunden: "
                 f"{s['found_host']} – Adresse übernehmen", "set_host")
        else:
            step("reach", "blocked", "Gerät nicht erreichbar – ist es auf Thread umgestellt, die IPv6-Adresse "
                 "(Border Router, Matter oder Shelly Cloud) unten eintragen", "set_host")
        return {"steps": steps, "on_thread": on_thread, "ready": False}
    if has_fw:
        step("firmware", "done", "Thread-Firmware installiert")
    elif s.get("thread_alt"):
        a = s["thread_alt"]
        step("firmware", "todo", f"Thread-Firmware installieren: {a.get('title')}"
             + (f" {a['version']}" if a.get("version") else "") + " (Gerät startet neu)", "firmware")
    else:
        step("firmware", "todo", "Thread-Firmware fehlt – erst auf 2.2.2 oder 2.3.0-beta1 aktualisieren, "
             "dann bietet das Gerät die Thread-Variante an", "open_web")
    if not ds.get("has_key"):
        step("dataset", "blocked", "HA kennt kein bevorzugtes Thread-Netz (Einstellungen → Thread)")
    else:
        step("dataset", "done", f"Thread-Netz in HA: {ds.get('network_name')} (Kanal {ds.get('channel')})")
    if on_thread:
        step("join", "done" if same_net or not ds else "warning",
             f"Im Thread-Netz »{ts.get('network_name')}« als {ts.get('status')}"
             + ("" if same_net or not ds else " – nicht das bevorzugte Netz von HA"))
    elif has_fw and ds.get("has_key"):
        step("join", "todo", "Auf Thread umstellen (WLAN wird abgeschaltet, Gerät startet neu)", "switch")
    else:
        step("join", "pending", "Auf Thread umstellen")
    host_ok = bool(s.get("entry_host")) and ":" in s["entry_host"]
    if on_thread:
        step("host", "done" if host_ok else "todo",
             f"Shelly-Integration nutzt IPv6 {s.get('entry_host')}" if host_ok
             else "Shelly-Integration auf die IPv6-Adresse umstellen", None if host_ok else "set_host")
    if s.get("matter_loaded"):
        if s.get("matter_device"):
            step("matter", "done", "In Matter eingebunden (" + (s["matter_device"].get("name") or "") + ")")
        elif not (s.get("matter_cfg") or {}).get("enable"):
            step("matter", "todo", "Matter im Gerät einschalten und über den Matter-Server einbinden", "commission")
        elif mst.get("num_fabrics") and not s.get("matter_device"):
            step("matter", "warning", f"Gerät ist in {mst['num_fabrics']} anderem/n Matter-Netz(en), aber nicht in HA – "
                 "dort »Gerät teilen« wählen und den angezeigten Code in HA unter Matter eingeben")
        else:
            step("matter", "todo", "Über den Matter-Server einbinden" + ("" if mst.get("commissionable")
                 else " (Kopplungsfenster zu – der Assistent startet das Gerät dafür neu)"), "commission")
    else:
        step("matter", "optional", "Matter-Integration nicht eingerichtet – Einbindung über Matter entfällt")
    ready = all(x["state"] in ("done", "optional") for x in steps)
    return {"steps": steps, "on_thread": on_thread, "ready": ready, "same_network": same_net}
