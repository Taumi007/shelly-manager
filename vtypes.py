"""Virtuelle Geräte: Typ-Katalog und Planung (ohne Home-Assistant-Import, testbar wie model.py).

Ein virtuelles Gerät verbindet mehrere echte Shellys zu einer Funktion, die lokal auf einem Shelly läuft
(Script) und dadurch auch ohne Home Assistant funktioniert. Der Manager bereitet die Geräte vor
(feste IPs, Webhooks), erzeugt die Scripts, lädt sie hoch und reicht das Ergebnis als HA-Entität weiter.

Neuen Typ hinzufügen:
1. Unterklasse von VType mit roles/options und compile() hier anlegen und in TYPES eintragen.
2. Script-Vorlage unter vscripts/<template>.js (Platzhalter __CFG__).
3. Optional eine Entität (entities = ("climate", …)); das Panel baut das Formular aus roles/options selbst.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

ID_RE = re.compile(r"^[a-z0-9]{4,12}$")
SCRIPT_PREFIX = "shm-vd-"
KVS_PREFIX = "shm_vd_"
# Bedienquellen eines Ausgangs, die als »am Gerät geschaltet« gelten (Wandschalter / Taster)
PHYSICAL_SOURCES = ("button", "switch", "input")
OUTPUTS = ("switch", "light")


class PlanError(Exception):
    """Konfiguration unvollständig oder widersprüchlich – Text geht ans Panel."""


@dataclass
class Role:
    key: str
    label: str
    kind: str              # channel | channels | sensor
    accepts: tuple = OUTPUTS  # Komponenten (switch, light, pm1, temperature, humidity)
    need_power: bool = False
    min: int = 1
    max: int = 1
    help: str = ""
    allow_entity: bool = False  # Sensor darf eine beliebige HA-Entität sein (nur mit Übertragung »ha«)
    show_if: dict = field(default_factory=dict)  # nur sichtbar/verwendet, wenn Option in den Werten liegt


@dataclass
class Option:
    key: str
    label: str
    type: str              # number | bool | enum | text
    default: Any = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    options: dict = field(default_factory=dict)
    help: str = ""
    advanced: bool = False


class VType:
    key = ""
    label = ""
    icon = "mdi:puzzle"
    description = ""
    template = ""
    roles: tuple[Role, ...] = ()
    options: tuple[Option, ...] = ()
    entities: tuple[str, ...] = ("switch",)   # »switch« = Automatik an/aus, gibt es für jeden Typ
    state_defaults: dict = {}

    def modes_for(self, vd: dict) -> dict[str, str]:
        """Betriebsarten dieses Geräts (Schlüssel → Anzeigename); leer = keine."""
        return {}

    def role_active(self, role: Role, vd: dict) -> bool:
        o = self.opts(vd)
        return all(o.get(k) in v for k, v in role.show_if.items())

    def describe(self) -> dict:
        return {"key": self.key, "label": self.label, "icon": self.icon, "description": self.description,
                "roles": [asdict(r) for r in self.roles], "options": [asdict(o) for o in self.options],
                "entities": list(self.entities), "state": dict(self.state_defaults)}

    def opts(self, vd: dict) -> dict:
        out = {o.key: o.default for o in self.options}
        for k, v in (vd.get("options") or {}).items():
            if k in out and v is not None:
                out[k] = v
        return out

    # ── gemeinsame Prüfungen ─────────────────────────────────────────────────
    def _members(self, vd: dict, role: Role) -> list[dict]:
        if not self.role_active(role, vd):
            return []
        val = (vd.get("members") or {}).get(role.key)
        items = val if isinstance(val, list) else ([val] if val else [])
        items = [x for x in items if isinstance(x, dict) and (x.get("mac") or x.get("entity_id"))]
        if len(items) < role.min:
            raise PlanError(f"{role.label}: bitte {'mindestens ' if role.max > 1 else ''}{role.min} auswählen")
        if len(items) > role.max:
            raise PlanError(f"{role.label}: höchstens {role.max}")
        for x in items:
            if x.get("mac"):
                comp = str(x.get("key", "")).split(":")[0]
                if comp not in role.accepts:
                    raise PlanError(f"{role.label}: {x.get('key')} passt nicht (erlaubt: {', '.join(role.accepts)})")
            elif not role.allow_entity:
                raise PlanError(f"{role.label}: bitte einen Shelly-Kanal wählen")
        return items

    def compile(self, vd: dict, devices: dict[str, dict]) -> dict:
        """→ {"scripts": {mac: cfg}, "webhooks": [...], "fixed_ip": [mac], "relay": {...}|None, "notes": [...]}."""
        raise NotImplementedError


def _dev(devices: dict, mac: str, label: str) -> dict:
    d = devices.get(mac)
    if not d:
        raise PlanError(f"{label}: Gerät {mac} ist nicht (mehr) im Katalog")
    if d.get("gen") == 1:
        raise PlanError(f"{label}: {d.get('name') or mac} ist ein Gen1-Gerät (keine Scripts)")
    return d


def target(member: dict, host_mac: str, devices: dict, label: str) -> dict:
    """Ziel-Kanal aus Sicht des Script-Geräts: leere IP = eigener Ausgang."""
    comp, _, idx = str(member["key"]).partition(":")
    if member["mac"] == host_mac:
        return {"ip": "", "c": comp, "id": int(idx or 0)}
    d = _dev(devices, member["mac"], label)
    if d.get("sleeping"):
        raise PlanError(f"{label}: {d.get('name')} schläft (Batterie) und kann nicht geschaltet werden")
    if not d.get("host"):
        raise PlanError(f"{label}: {d.get('name') or member['mac']} hat keine bekannte IP-Adresse")
    return {"ip": d["host"], "c": comp, "id": int(idx or 0)}


def _script_host(devices: dict, mac: str, label: str) -> dict:
    d = _dev(devices, mac, label)
    if d.get("sleeping"):
        raise PlanError(f"{label}: {d.get('name')} schläft (Batterie) – Scripts laufen nur auf Geräten mit Netzteil")
    if not d.get("host"):
        raise PlanError(f"{label}: {d.get('name') or mac} hat keine bekannte IP-Adresse")
    return d


def _remote_macs(targets_members: list[dict], host_mac: str) -> list[str]:
    return sorted({m["mac"] for m in targets_members if m.get("mac") and m["mac"] != host_mac})


# ── Master/Slave ──────────────────────────────────────────────────────────────
class MasterSlave(VType):
    key = "master_slave"
    label = "Master/Slave-Steckdosen"
    icon = "mdi:power-socket-eu"
    description = ("Ein Gerät mit Leistungsmessung (z. B. PC an einem Plug) schaltet weitere Ausgänge mit: "
                   "über der Einschaltschwelle ein, nach einer Wartezeit unter der Ausschaltschwelle aus.")
    template = "master_slave"
    roles = (
        Role("master", "Master (mit Leistungsmessung)", "channel", accepts=("switch", "pm1"), need_power=True,
             help="Das Script läuft auf diesem Gerät."),
        Role("slaves", "Slaves (werden mitgeschaltet)", "channels", min=1, max=12),
    )
    options = (
        Option("on_w", "Einschalten ab", "number", 5, 0.5, 3000, 0.5, "W"),
        Option("off_w", "Ausschalten unter", "number", 5, 0.5, 3000, 0.5, "W", help="Etwas unter der Einschaltschwelle verhindert Flattern."),
        Option("on_delay", "Einschaltverzögerung", "number", 1, 0, 600, 1, "s"),
        Option("off_delay", "Ausschaltverzögerung", "number", 15, 0, 3600, 1, "s"),
        Option("master_off", "Slaves sofort aus, wenn der Master-Ausgang ausgeschaltet wird", "bool", True),
    )

    def compile(self, vd: dict, devices: dict) -> dict:
        o = self.opts(vd)
        master = self._members(vd, self.roles[0])[0]
        slaves = self._members(vd, self.roles[1])
        if o["off_w"] > o["on_w"]:
            raise PlanError("Die Ausschaltschwelle darf nicht über der Einschaltschwelle liegen")
        _script_host(devices, master["mac"], "Master")
        if any(s["mac"] == master["mac"] and s["key"] == master["key"] for s in slaves):
            raise PlanError("Der Master kann nicht gleichzeitig Slave sein")
        mcomp, _, midx = master["key"].partition(":")
        cfg = {"id": vd["id"], "m": f"{mcomp}:{int(midx or 0)}", "on": float(o["on_w"]), "off": float(o["off_w"]),
               "don": int(o["on_delay"]), "doff": int(o["off_delay"]), "mo": bool(o["master_off"]),
               "t": [target(s, master["mac"], devices, "Slave") for s in slaves]}
        return {"scripts": {master["mac"]: {"template": self.template, "cfg": cfg}}, "webhooks": [],
                "fixed_ip": _remote_macs(slaves, master["mac"]), "relay": None, "notes": []}


# ── Lichtgruppe ───────────────────────────────────────────────────────────────
class LightGroup(VType):
    key = "light_group"
    label = "Lichtgruppe"
    icon = "mdi:lightbulb-group"
    description = ("Ein Licht (Leitkanal) schaltet weitere mit. Wahlweise nur am Wandschalter und nur in eine "
                   "Richtung – z. B. »Wandschalter aus schaltet alle aus, ein schaltet nur das eigene Licht«.")
    template = "light_group"
    roles = (
        Role("leader", "Leitkanal", "channel", help="Das Script läuft auf diesem Gerät."),
        Role("members", "Mitglieder", "channels", min=1, max=16),
    )
    options = (
        Option("mode", "Mitschalten", "enum", "sync",
               options={"sync": "Ein und aus", "off": "Nur aus", "on": "Nur ein"}),
        Option("source", "Auslöser", "enum", "any",
               options={"any": "Jede Änderung (auch HA, App, Timer)", "physical": "Nur Wandschalter / Taster am Gerät"}),
    )

    def compile(self, vd: dict, devices: dict) -> dict:
        o = self.opts(vd)
        leader = self._members(vd, self.roles[0])[0]
        members = self._members(vd, self.roles[1])
        _script_host(devices, leader["mac"], "Leitkanal")
        if any(x["mac"] == leader["mac"] and x["key"] == leader["key"] for x in members):
            raise PlanError("Der Leitkanal kann nicht gleichzeitig Mitglied sein")
        lcomp, _, lidx = leader["key"].partition(":")
        cfg = {"id": vd["id"], "l": f"{lcomp}:{int(lidx or 0)}", "md": o["mode"],
               "src": list(PHYSICAL_SOURCES) if o["source"] == "physical" else [],
               "t": [target(x, leader["mac"], devices, "Mitglied") for x in members]}
        return {"scripts": {leader["mac"]: {"template": self.template, "cfg": cfg}}, "webhooks": [],
                "fixed_ip": _remote_macs(members, leader["mac"]), "relay": None, "notes": []}


# ── Thermostat / Hygrostat ────────────────────────────────────────────────────
class _Regulator(VType):
    """Gemeinsame Logik: Sensor liefert Messwerte, Script regelt mit Hysterese einen oder mehrere Ausgänge."""

    template = "regulator"
    quantity = "t"          # t = Temperatur (tC), h = Luftfeuchte (rh)
    sensor_comp = "temperature"
    event = "temperature.change"
    token = "${ev.tC}"
    field_name = "tC"
    modes: dict[str, str] = {}

    def _base_options(self, hyst, setpoint, lo, hi, unit, step) -> tuple[Option, ...]:
        return (
            Option("transport", "Messwert-Übertragung", "enum", "webhook",
                   options={"webhook": "Webhook vom Sensor (direkt, ohne HA)",
                            "mqtt": "MQTT (beide Geräte am selben Broker)",
                            "ha": "Über Home Assistant (jeder HA-Sensor möglich)",
                            "local": "Script läuft auf dem Sensor (Sensor mit Netzteil)"}),
            Option("ha_relay", "Messwerte zusätzlich über HA nachliefern", "bool", True,
                   help="Überbrückt verpasste Webhooks und liefert sofort nach dem Einrichten einen Wert."),
            Option("hysteresis", "Hysterese (±)", "number", hyst, step, hi - lo, step, unit),
            Option("min_cycle", "Mindestlaufzeit / -pause", "number", 60, 0, 3600, 10, "s",
                   help="Schützt Relais und Geräte vor zu häufigem Schalten."),
            Option("timeout", "Kein Messwert seit", "number", 240, 0, 1440, 10, "min",
                   help="Danach greift das Verhalten ohne Messwert. 0 = nie."),
            Option("failsafe", "Ohne Messwert", "enum", "off", options={"off": "Ausschalten", "keep": "Zustand halten"}),
            Option("setpoint", "Startwert Sollwert", "number", setpoint, lo, hi, step, unit, advanced=True),
            Option("min", "Kleinster Sollwert", "number", lo, lo, hi, step, unit, advanced=True),
            Option("max", "Größter Sollwert", "number", hi, lo, hi, step, unit, advanced=True),
            Option("mqtt_topic", "MQTT-Thema des Sensors", "text", "", advanced=True,
                   help="Leer = <Topic-Präfix des Sensors>/events/rpc"),
        )

    # Richtung je Modus und Ausgangsgruppe: u = Ausgang erhöht den Wert, d = senkt ihn, "" = aus
    def directions(self, vd: dict) -> dict[str, list[str]]:
        raise NotImplementedError

    def modes_for(self, vd: dict) -> dict[str, str]:
        return {k: v for k, v in self.modes.items() if k in self.directions(vd) or k == "off"}

    def groups(self, vd: dict) -> tuple[list[dict], list[dict]]:
        """(Gruppe 0, Gruppe 1) der Ausgänge."""
        return self._members(vd, self.roles[1]), []

    @property
    def state_defaults(self) -> dict:  # type: ignore[override]
        return {"en": True, "md": next(iter(self.modes)), "sp": next(o.default for o in self.options if o.key == "setpoint")}

    def compile(self, vd: dict, devices: dict) -> dict:
        o = self.opts(vd)
        sensor = self._members(vd, self.roles[0])[0]
        g0, g1 = self.groups(vd)
        actors = g0 + g1
        if not actors:
            raise PlanError("Bitte mindestens einen Ausgang wählen")
        tr = o["transport"]
        notes: list[str] = []
        if not sensor.get("mac") and tr != "ha":
            raise PlanError("Ein Sensor, der kein Shelly ist, geht nur mit der Übertragung »Über Home Assistant«")
        sdev = _dev(devices, sensor["mac"], "Sensor") if sensor.get("mac") else None
        if tr == "local":
            host = sensor["mac"]
            _script_host(devices, host, "Sensor")
        else:
            hosts = {a["mac"] for a in actors}
            if len(hosts) > 1:
                raise PlanError("Mehrere Ausgänge müssen am selben Gerät hängen – oder das Script läuft auf dem Sensor")
            host = actors[0]["mac"]
            _script_host(devices, host, "Ausgang")
        if tr in ("webhook", "mqtt") and sdev is None:
            raise PlanError("Für Webhook/MQTT muss der Sensor ein Shelly sein")
        comp, _, idx = str(sensor.get("key") or f"{self.sensor_comp}:0").partition(":")
        sk = f"{comp}:{int(idx or 0)}"
        if sensor.get("mac") and comp != self.sensor_comp:
            raise PlanError(f"Sensor: {sk} liefert keine {('Temperatur' if self.quantity == 't' else 'Luftfeuchte')}")
        if o["min"] >= o["max"]:
            raise PlanError("Kleinster Sollwert muss unter dem größten liegen")
        cfg = {"id": vd["id"], "q": self.quantity, "f": self.field_name, "sk": sk, "loc": tr == "local",
               "hy": float(o["hysteresis"]), "mc": int(o["min_cycle"]), "to": int(o["timeout"]) * 60,
               "fs": o["failsafe"], "mq": "", "t": [target(a, host, devices, "Ausgang") for a in g0],
               "t2": [target(a, host, devices, "Ausgang") for a in g1], "mm": self.directions(vd)}
        webhooks: list[dict] = []
        if tr == "mqtt":
            prefix = (sdev.get("mqtt_prefix") or "").strip()
            topic = (o.get("mqtt_topic") or "").strip() or (f"{prefix}/events/rpc" if prefix else "")
            if not topic:
                raise PlanError("MQTT-Thema des Sensors unbekannt – bitte unter »Erweitert« eintragen")
            cfg["mq"] = topic
            notes.append("MQTT muss an Sensor und Ausgangsgerät aktiv und mit demselben Broker verbunden sein "
                         "(beim Sensor »RPC-Statusmeldungen« an).")
        if tr == "webhook":
            webhooks.append({"mac": sensor["mac"], "host_mac": host, "event": self.event, "cid": int(idx or 0),
                             "token": self.token, "sleeping": bool(sdev.get("sleeping"))})
        # Feste IP: Ziele, die das Script per HTTP schaltet, und das Script-Gerät, wenn der Sensor es per Webhook ruft
        fixed = set(_remote_macs(actors, host))
        if tr == "webhook":
            fixed.add(host)
        relay = None
        if o["ha_relay"] or tr == "ha":
            relay = {"entity_id": sensor.get("entity_id"), "host_mac": host}
        return {"scripts": {host: {"template": self.template, "cfg": cfg}}, "webhooks": webhooks,
                "fixed_ip": sorted(fixed), "relay": relay, "notes": notes}


class Thermostat(_Regulator):
    key = "thermostat"
    label = "Thermostat"
    icon = "mdi:thermostat"
    description = ("Ein Temperatursensor (z. B. H&T, Add-on, BLU über HA) regelt Heizung oder Kühlung an einem "
                   "Shelly-Ausgang. Läuft lokal auf dem Shelly und erscheint in HA als Thermostat.")
    quantity, sensor_comp, event, token, field_name = "t", "temperature", "temperature.change", "${ev.tC}", "tC"
    modes = {"heat": "Heizen", "cool": "Kühlen", "off": "Aus"}
    entities = ("switch", "climate")
    roles = (
        Role("sensor", "Temperatursensor", "sensor", accepts=("temperature",), allow_entity=True),
        Role("actors", "Ausgang (Heizung / Kühlung)", "channels", max=4),
    )

    def __init__(self) -> None:
        self.options = self._base_options(0.3, 21.0, 5.0, 30.0, "°C", 0.1)

    def directions(self, vd: dict) -> dict[str, list[str]]:
        return {"heat": ["u", ""], "cool": ["d", ""]}


class Hygrostat(_Regulator):
    key = "hygrostat"
    label = "Hygrostat"
    icon = "mdi:water-percent"
    description = ("Ein Feuchtesensor schaltet Entfeuchter, Lüfter oder Befeuchter. Läuft lokal auf dem Shelly "
                   "und erscheint in HA als Luftbefeuchter/-entfeuchter.")
    quantity, sensor_comp, event, token, field_name = "h", "humidity", "humidity.change", "${ev.rh}", "rh"
    modes = {"auto": "Automatisch", "dry": "Entfeuchten", "wet": "Befeuchten", "off": "Aus"}
    entities = ("switch", "humidifier")
    roles = (
        Role("sensor", "Feuchtesensor", "sensor", accepts=("humidity",), allow_entity=True),
        Role("actors", "Entfeuchter / Lüfter", "channels", min=0, max=4, show_if={"function": ["dry", "both"]}),
        Role("actors_wet", "Befeuchter", "channels", min=0, max=4, show_if={"function": ["wet", "both"]}),
    )

    def __init__(self) -> None:
        self.options = (Option("function", "Betriebsart", "enum", "dry",
                               options={"dry": "Entfeuchten", "wet": "Befeuchten",
                                        "both": "Beides (Entfeuchter und Befeuchter)"}),
                        *self._base_options(3.0, 60.0, 30.0, 80.0, "%", 1.0))

    def directions(self, vd: dict) -> dict[str, list[str]]:
        fn = self.opts(vd)["function"]
        if fn == "wet":
            return {"wet": ["", "u"]}
        if fn == "both":
            # Automatisch: unter dem Sollwert befeuchten, darüber entfeuchten – nie beides zugleich
            return {"auto": ["d", "u"], "dry": ["d", ""], "wet": ["", "u"]}
        return {"dry": ["d", ""]}

    def groups(self, vd: dict) -> tuple[list[dict], list[dict]]:
        g0, g1 = self._members(vd, self.roles[1]), self._members(vd, self.roles[2])
        fn = self.opts(vd)["function"]
        if fn in ("dry", "both") and not g0:
            raise PlanError("Entfeuchter / Lüfter: bitte mindestens 1 auswählen")
        if fn in ("wet", "both") and not g1:
            raise PlanError("Befeuchter: bitte mindestens 1 auswählen")
        if {(a["mac"], a["key"]) for a in g0} & {(a["mac"], a["key"]) for a in g1}:
            raise PlanError("Ein Ausgang kann nicht gleichzeitig Entfeuchter und Befeuchter sein")
        return g0, g1


TYPES: dict[str, VType] = {t.key: t for t in (MasterSlave(), LightGroup(), Thermostat(), Hygrostat())}


def catalog() -> list[dict]:
    return [t.describe() for t in TYPES.values()]


def plan(vd: dict, devices: dict[str, dict]) -> dict:
    t = TYPES.get(vd.get("type"))
    if t is None:
        raise PlanError(f"Unbekannter Typ {vd.get('type')!r}")
    if not ID_RE.match(str(vd.get("id", ""))):
        raise PlanError("Ungültige Kennung")
    return t.compile(vd, devices)


def initial_state(vd: dict) -> dict:
    t = TYPES[vd["type"]]
    st = {"en": True, **(t.state_defaults or {})}
    modes = t.modes_for(vd)
    if modes:
        st["md"] = next(iter(modes))
    if "sp" in st:
        st["sp"] = float(t.opts(vd).get("setpoint", st["sp"]))
    return st


def fit_state(vd: dict, state: dict | None) -> dict:
    """Gespeicherten Zustand an eine geänderte Konfiguration anpassen (z. B. Modus fällt weg)."""
    t = TYPES[vd["type"]]
    st = {**initial_state(vd), **(state or {})}
    modes = t.modes_for(vd)
    if modes and st.get("md") not in modes:
        st["md"] = next(iter(modes))
    if modes and st.get("last_md") not in modes:
        st.pop("last_md", None)
    return st


def clamp_state(vd: dict, state: dict) -> dict:
    """Werte aus HA/Panel prüfen, bevor sie aufs Gerät gehen."""
    t = TYPES[vd["type"]]
    out = {**initial_state(vd), **(vd.get("state") or {})}
    if "en" in state:
        out["en"] = bool(state["en"])
    if "md" in state and isinstance(t, _Regulator):
        if state["md"] not in t.modes_for(vd):
            raise PlanError(f"Unbekannter Modus {state['md']!r}")
        out["md"] = state["md"]
    if "sp" in state and isinstance(t, _Regulator):
        o = t.opts(vd)
        out["sp"] = round(min(max(float(state["sp"]), float(o["min"])), float(o["max"])), 2)
    return out


def kvs_value(state: dict) -> str:
    """Kompakter KVS-Wert (max. 255 Zeichen), ohne JSON-Bibliothek im Script lesbar über JSON.parse."""
    parts = [f'"en":{"true" if state.get("en", True) else "false"}']
    if "md" in state:
        parts.append(f'"md":"{state["md"]}"')
    if "sp" in state:
        parts.append(f'"sp":{float(state["sp"]):g}')
    return "{" + ",".join(parts) + "}"


def webhook_url(host_ip: str, script_id: int, token: str) -> str:
    return f"http://{host_ip}/script/{int(script_id)}/v?v={token}"
