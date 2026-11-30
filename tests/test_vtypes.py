"""Tests für vtypes.py – laufen mit pytest oder direkt: python3 tests/test_vtypes.py"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("sm_vtypes", ROOT / "vtypes.py")
vt = importlib.util.module_from_spec(_spec)
sys.modules["sm_vtypes"] = vt
_spec.loader.exec_module(vt)

DEV = {
    "PC": {"name": "Büro PC", "host": "10.0.0.10", "gen": 2},
    "MON": {"name": "Büro Monitor", "host": "10.0.0.11", "gen": 3},
    "AMP": {"name": "Büro Lautsprecher", "host": "10.0.0.12", "gen": 2},
    "HT": {"name": "Bad H&T", "host": "10.0.0.20", "gen": 3, "sleeping": True, "mqtt_prefix": "shellyhtg3-x"},
    "HEAT": {"name": "Bad Heizung", "host": "10.0.0.21", "gen": 2},
    "OLD": {"name": "Alt", "host": "10.0.0.30", "gen": 1},
}


def raises(fn, text):
    try:
        fn()
    except vt.PlanError as err:
        assert text in str(err), err
        return
    raise AssertionError("PlanError erwartet")


def test_master_slave_plan():
    vd = {"id": "ab12cd", "type": "master_slave", "members": {
        "master": {"mac": "PC", "key": "switch:0"},
        "slaves": [{"mac": "MON", "key": "switch:0"}, {"mac": "AMP", "key": "switch:0"}, {"mac": "PC", "key": "switch:1"}]},
        "options": {"on_w": 5, "off_w": 4}}
    p = vt.plan(vd, DEV)
    cfg = p["scripts"]["PC"]["cfg"]
    assert p["scripts"]["PC"]["template"] == "master_slave"
    assert cfg["m"] == "switch:0" and cfg["on"] == 5 and cfg["off"] == 4 and cfg["doff"] == 15
    assert cfg["t"] == [{"ip": "10.0.0.11", "c": "switch", "id": 0}, {"ip": "10.0.0.12", "c": "switch", "id": 0},
                        {"ip": "", "c": "switch", "id": 1}]
    assert p["fixed_ip"] == ["AMP", "MON"]


def test_master_slave_errors():
    base = {"id": "ab12cd", "type": "master_slave"}
    raises(lambda: vt.plan({**base, "members": {"master": {"mac": "PC", "key": "switch:0"}, "slaves": []}}, DEV), "mindestens 1")
    raises(lambda: vt.plan({**base, "members": {"master": {"mac": "PC", "key": "switch:0"},
                                               "slaves": [{"mac": "PC", "key": "switch:0"}]}}, DEV), "gleichzeitig")
    raises(lambda: vt.plan({**base, "members": {"master": {"mac": "OLD", "key": "switch:0"},
                                               "slaves": [{"mac": "MON", "key": "switch:0"}]}}, DEV), "Gen1")
    raises(lambda: vt.plan({**base, "members": {"master": {"mac": "PC", "key": "switch:0"},
                                               "slaves": [{"mac": "MON", "key": "switch:0"}]}, "options": {"on_w": 3, "off_w": 8}}, DEV),
           "Ausschaltschwelle")
    raises(lambda: vt.plan({**base, "members": {"master": {"mac": "PC", "key": "temperature:0"},
                                               "slaves": [{"mac": "MON", "key": "switch:0"}]}}, DEV), "passt nicht")


def test_light_group_physical_off_only():
    vd = {"id": "lg0001", "type": "light_group", "members": {
        "leader": {"mac": "MON", "key": "switch:0"}, "members": [{"mac": "AMP", "key": "light:0"}]},
        "options": {"mode": "off", "source": "physical"}}
    cfg = vt.plan(vd, DEV)["scripts"]["MON"]["cfg"]
    assert cfg["md"] == "off" and cfg["src"] == list(vt.PHYSICAL_SOURCES)
    assert cfg["t"] == [{"ip": "10.0.0.12", "c": "light", "id": 0}]


def test_thermostat_webhook_on_actor():
    vd = {"id": "th0001", "type": "thermostat", "members": {
        "sensor": {"mac": "HT", "key": "temperature:0"}, "actors": [{"mac": "HEAT", "key": "switch:0"}]}}
    p = vt.plan(vd, DEV)
    assert list(p["scripts"]) == ["HEAT"]
    cfg = p["scripts"]["HEAT"]["cfg"]
    assert cfg["loc"] is False and cfg["sk"] == "temperature:0" and cfg["f"] == "tC" and cfg["to"] == 240 * 60
    assert cfg["t"] == [{"ip": "", "c": "switch", "id": 0}]
    assert p["webhooks"] == [{"mac": "HT", "host_mac": "HEAT", "event": "temperature.change", "cid": 0,
                              "token": "${ev.tC}", "sleeping": True}]
    assert p["fixed_ip"] == ["HEAT"]
    assert p["relay"] == {"entity_id": None, "host_mac": "HEAT"}
    assert vt.webhook_url("10.0.0.21", 3, "${ev.tC}") == "http://10.0.0.21/script/3/v?v=${ev.tC}"


def test_thermostat_variants():
    base = {"id": "th0001", "type": "thermostat"}
    # Batteriesensor kann kein Script ausführen
    raises(lambda: vt.plan({**base, "members": {"sensor": {"mac": "HT", "key": "temperature:0"},
                                               "actors": [{"mac": "HEAT", "key": "switch:0"}]},
                            "options": {"transport": "local"}}, DEV), "schläft")
    # Beliebiger HA-Sensor nur über HA
    ent = {"sensor": {"entity_id": "sensor.aqara_bad"}, "actors": [{"mac": "HEAT", "key": "switch:0"}]}
    raises(lambda: vt.plan({**base, "members": ent}, DEV), "Über Home Assistant")
    p = vt.plan({**base, "members": ent, "options": {"transport": "ha"}}, DEV)
    assert p["webhooks"] == [] and p["fixed_ip"] == [] and p["relay"]["entity_id"] == "sensor.aqara_bad"
    # MQTT: Thema aus dem Topic-Präfix des Sensors
    p = vt.plan({**base, "members": {"sensor": {"mac": "HT", "key": "temperature:0"},
                                    "actors": [{"mac": "HEAT", "key": "switch:0"}]}, "options": {"transport": "mqtt"}}, DEV)
    assert p["scripts"]["HEAT"]["cfg"]["mq"] == "shellyhtg3-x/events/rpc"
    # Ausgänge auf verschiedenen Geräten nur, wenn das Script auf dem Sensor läuft
    raises(lambda: vt.plan({**base, "members": {"sensor": {"mac": "HT", "key": "temperature:0"},
                                               "actors": [{"mac": "HEAT", "key": "switch:0"}, {"mac": "MON", "key": "switch:0"}]}}, DEV),
           "selben Gerät")


def test_hygrostat_and_state():
    vd = {"id": "hy0001", "type": "hygrostat", "members": {
        "sensor": {"mac": "HT", "key": "humidity:0"}, "actors": [{"mac": "HEAT", "key": "switch:0"}]}}
    p = vt.plan(vd, DEV)
    cfg = p["scripts"]["HEAT"]["cfg"]
    assert cfg["f"] == "rh" and p["webhooks"][0]["event"] == "humidity.change"
    assert cfg["mm"] == {"dry": ["d", ""]} and cfg["t2"] == []
    assert vt.TYPES["hygrostat"].modes_for(vd) == {"dry": "Entfeuchten", "off": "Aus"}
    st = vt.initial_state(vd)
    assert st == {"en": True, "md": "dry", "sp": 60.0}
    raises(lambda: vt.clamp_state(vd, {"md": "wet"}), "Unbekannter Modus")
    st = vt.clamp_state({**vd, "state": st}, {"sp": 95})
    assert st["sp"] == 80.0
    assert json.loads(vt.kvs_value(st)) == {"en": True, "md": "dry", "sp": 80}


def test_hygrostat_functions():
    base = {"id": "hy0001", "type": "hygrostat"}
    sensor = {"mac": "HT", "key": "humidity:0"}
    # Nur befeuchten: Befeuchter-Rolle zählt, Entfeuchter-Rolle wird ignoriert
    vd = {**base, "options": {"function": "wet"}, "members": {"sensor": sensor,
          "actors": [{"mac": "MON", "key": "switch:0"}], "actors_wet": [{"mac": "HEAT", "key": "switch:0"}]}}
    cfg = vt.plan(vd, DEV)["scripts"]["HEAT"]["cfg"]
    assert cfg["t"] == [] and cfg["t2"] == [{"ip": "", "c": "switch", "id": 0}] and cfg["mm"] == {"wet": ["", "u"]}
    assert vt.initial_state(vd)["md"] == "wet"
    # Beides: zwei Gruppen am selben Gerät, Modus »Automatisch« zuerst
    vd = {**base, "options": {"function": "both"}, "members": {"sensor": sensor,
          "actors": [{"mac": "HEAT", "key": "switch:0"}], "actors_wet": [{"mac": "HEAT", "key": "switch:1"}]}}
    cfg = vt.plan(vd, DEV)["scripts"]["HEAT"]["cfg"]
    assert cfg["mm"]["auto"] == ["d", "u"] and len(cfg["t"]) == 1 and len(cfg["t2"]) == 1
    assert list(vt.TYPES["hygrostat"].modes_for(vd)) == ["auto", "dry", "wet", "off"]
    assert vt.initial_state(vd)["md"] == "auto"
    raises(lambda: vt.plan({**vd, "members": {"sensor": sensor, "actors": [{"mac": "HEAT", "key": "switch:0"}]}}, DEV),
           "Befeuchter")
    raises(lambda: vt.plan({**vd, "members": {"sensor": sensor, "actors": [{"mac": "HEAT", "key": "switch:0"}],
                                              "actors_wet": [{"mac": "HEAT", "key": "switch:0"}]}}, DEV), "gleichzeitig")
    # Betriebsart von »Beides« auf »Entfeuchten« geändert → gespeicherter Modus »auto« fällt weg
    st = vt.fit_state({**vd, "options": {"function": "dry"}}, {"en": False, "md": "auto", "sp": 55, "last_md": "wet"})
    assert st == {"en": False, "md": "dry", "sp": 55}


def test_catalog_is_json():
    cat = vt.catalog()
    json.dumps(cat)
    assert {t["key"] for t in cat} == {"master_slave", "light_group", "thermostat", "hygrostat"}
    for t in cat:
        assert (ROOT / "vscripts" / f"{vt.TYPES[t['key']].template}.js").exists()


def test_scripts_parse():
    """Scripts zusammensetzen wie virtual.py und mit Node auf Syntax prüfen (falls vorhanden)."""
    common = (ROOT / "vscripts" / "_common.js").read_text()
    for name in {t.template for t in vt.TYPES.values()}:
        code = re.sub(r"__\w+__", "x", common.replace("__CFG__", "{}")) + (ROOT / "vscripts" / f"{name}.js").read_text()
        assert ".shift(" not in code and ".indexOf(" not in code, name
        try:
            subprocess.run(["node", "-e", "new Function(require('fs').readFileSync(0,'utf8'))"], input=code, text=True,
                           check=True, capture_output=True)
        except FileNotFoundError:
            return


def test_scripts_simulation():
    """Regel-Logik der Scripts mit nachgebauter Shelly-API (tests/sim_vscripts.js)."""
    try:
        subprocess.run(["node", str(ROOT / "tests" / "sim_vscripts.js")], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        return


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
