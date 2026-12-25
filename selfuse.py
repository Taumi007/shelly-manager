"""Eigenverbrauch der Shellys: Profil wählen und Leistung berechnen (ohne HA-Abhängigkeiten).

Die gemessene Leistung der angeschlossenen Verbraucher bleibt unverändert – der Eigenverbrauch ist ein
zusätzlicher Wert pro Gerät (nicht pro Kanal). Werte siehe selfuse_profiles.py.
"""

from __future__ import annotations

from typing import Any

from .selfuse_profiles import ALIASES, MANUFACTURER_MAX, POWERCALC

ALL_FLAGS = ("wlan", "bt", "eco", "ap", "led", "lan", "addon", "disp0", "disp50", "disp100")


def device_flags(config: dict | None, status: dict | None) -> set[str]:
    """Einstellungen, die den Eigenverbrauch beeinflussen, aus Konfiguration und Status des Geräts."""
    cfg, st = config or {}, status or {}
    flags: set[str] = set()
    wifi, wst = cfg.get("wifi") or {}, st.get("wifi") or {}
    if wst.get("sta_ip") or (not wst and (wifi.get("sta") or {}).get("enable")):
        flags.add("wlan")
    if (wifi.get("ap") or {}).get("enable"):
        flags.add("ap")
    if (cfg.get("eth") or {}).get("enable") and (st.get("eth") or {}).get("ip"):
        flags.add("lan")
    ble = cfg.get("ble") or {}
    if "enable" in ble:
        bt = bool(ble["enable"])
    else:  # z. B. Pro-Geräte: kein Schalter, Bluetooth läuft (Scanner/Advertising)
        bst = st.get("ble") or {}
        bt = bool(bst.get("flags") or bst.get("addr"))
    if bt:
        flags.add("bt")
    dev = (cfg.get("sys") or {}).get("device") or {}
    if dev.get("eco_mode"):
        flags.add("eco")
    if dev.get("addon_type"):
        flags.add("addon")
    leds = ((cfg.get("plugs_ui") or {}).get("leds") or {})
    if leds.get("mode") not in (None, "off"):
        flags.add("led")
    ui = cfg.get("ui") or {}
    if "idle_brightness" in ui:
        b = ui.get("idle_brightness") or 0
        flags.add("disp" + str(min((0, 50, 100), key=lambda x: abs(x - b))))
    return flags


def profile(model_id: str | None, flags: set[str]) -> dict | None:
    """Passende Variante für ein Modell, oder None, wenn nichts bekannt ist."""
    if not model_id:
        return None
    note = None
    key = model_id
    if key in ALIASES:
        key, note = ALIASES[key]
    if key in MANUFACTURER_MAX:
        name, watt, url = MANUFACTURER_MAX[key]
        return {"model": name, "source": "manufacturer_max", "estimate": True, "url": url, "note": note,
                "match": "fixed", "variant": None, "standby": watt, "on": None, "per_channel": None, "multi": False}
    spec = POWERCALC.get(key)
    if spec is None:
        return None
    variants = spec["variants"]
    known = set().union(*(set(v[0]) for v in variants if v[0] is not None))
    want = flags & known
    exact = [v for v in variants if v[0] is not None and set(v[0]) == want]
    other = [v for v in variants if v[0] is None]
    if exact:
        pick, match = exact[0], "exact"
    elif other:
        pick, match = other[0], "other"
    else:
        # Nächstliegende Einstellung; bei Gleichstand den höheren Wert (lieber etwas zu viel als zu wenig)
        pick = min((v for v in variants), key=lambda v: (len(set(v[0]) ^ want), -v[1]))
        match = "nearest"
    fl, sb, on, ch = pick
    return {"model": spec["name"], "source": "powercalc", "estimate": False, "url": None, "note": note,
            "match": match, "variant": "+".join(fl) if fl else "other", "standby": sb, "on": on,
            "per_channel": ch, "multi": spec["multi"], "profile_id": key}


def object_id(area: str | None, name: str | None, slugify, suffix: str = "eigenverbrauch") -> str | None:
    """»<bereich>_<gerät>_eigenverbrauch« – den Bereich nicht doppeln, wenn der Name schon damit beginnt."""
    name, area = (name or "").strip(), (area or "").strip()
    if not name:
        return None
    if area and not name.casefold().startswith(area.casefold()):
        name = f"{area} {name}"
    return f"{slugify(name)}_{suffix}"


def outputs_on(status: dict | None) -> int:
    return sum(1 for k, v in (status or {}).items()
               if k.startswith("switch:") and isinstance(v, dict) and v.get("output"))


def power(prof: dict, status: dict | None) -> float:
    n = outputs_on(status)
    watt = prof["standby"]
    if prof.get("multi") and prof.get("per_channel"):
        watt += prof["per_channel"] * n
    elif n and prof.get("on") is not None:
        watt = prof["on"]
    return round(watt, 3)


def attributes(prof: dict, flags: set[str], status: dict | None) -> dict[str, Any]:
    out = {"source": prof["source"], "estimate": prof["estimate"], "model": prof["model"],
           "match": prof["match"], "settings": sorted(flags), "outputs_on": outputs_on(status),
           "standby_w": prof["standby"]}
    if prof.get("variant"):
        out["variant"] = prof["variant"]
    if prof.get("on") is not None:
        out["on_w"] = prof["on"]
    if prof.get("per_channel"):
        out["per_channel_w"] = prof["per_channel"]
    if prof.get("note"):
        out["note"] = prof["note"]
    if prof["estimate"]:
        out["note"] = "Schätzwert: Obergrenze laut Hersteller"
        out["url"] = prof["url"]
    return out
