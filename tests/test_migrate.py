"""Tests für migrate.py – laufen mit pytest oder direkt: python3 tests/test_migrate.py"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("sm_migrate", Path(__file__).parents[1] / "migrate.py")
mg = importlib.util.module_from_spec(_spec)
sys.modules["sm_migrate"] = mg
_spec.loader.exec_module(mg)

OLD_MAC = "A1B2C3D4E5F6"
NEW_MAC = "0A0B0C0D0E0F"

# Plus Plug S (alt) und Plug M Gen3 (neu), gekürzt
OLD = {
    "sys": {"device": {"name": "Büro Steckdose PC", "mac": OLD_MAC, "eco_mode": True, "discoverable": True},
            "location": {"tz": "Europe/Vienna"}, "sntp": {"server": "time.google.com"},
            "ui_data": {"consumption_types": ["light"]}, "cfg_rev": 31},
    "wifi": {"sta": {"ssid": "IoT"}},
    "ble": {"enable": False, "rpc": {"enable": False}},
    "cloud": {"enable": False, "server": "x"},
    "mqtt": {"enable": True, "server": "10.0.0.5:1883", "user": "shelly", "topic_prefix": "shellyplusplugs-a1b2c3d4e5f6"},
    "switch:0": {"id": 0, "name": "Büro Steckdose PC", "initial_state": "restore_last", "auto_off": True,
                 "auto_off_delay": 300.0, "power_limit": 2800, "in_mode": "momentary"},
    "plugs_ui": {"leds": {"mode": "power", "night_mode": {"enable": True, "brightness": 10}}},
    "knx": {"enable": False},
}
NEW = {
    "sys": {"device": {"name": None, "mac": NEW_MAC, "eco_mode": False, "discoverable": True},
            "location": {"tz": "Europe/Berlin"}, "sntp": {"server": "time.google.com"},
            "ui_data": {}, "cfg_rev": 2},
    "wifi": {"sta": {"ssid": "IoT"}},
    "ble": {"enable": True, "rpc": {"enable": True}, "observer": {"enable": False}},
    "cloud": {"enable": True, "server": "y"},
    "mqtt": {"enable": False, "server": None, "user": None, "topic_prefix": "shellyplugmg3-0a0b0c0d0e0f"},
    "switch:0": {"id": 0, "name": None, "initial_state": "off", "auto_off": False, "auto_off_delay": 60.0,
                 "power_limit": 3500},
    "plugs_ui": {"leds": {"mode": "switch", "night_mode": {"enable": False, "brightness": 10}}},
}


def test_config_patch_across_models():
    p = mg.config_patch(OLD, NEW, OLD_MAC)
    calls = {c["key"]: c for c in p["calls"]}
    # Identität, Namen und WLAN bleiben unangetastet
    assert "wifi" not in calls
    sys_ = calls["sys"]["params"]["config"]
    assert sys_ == {"device": {"eco_mode": True}, "location": {"tz": "Europe/Vienna"}}
    # Kanal: Werte, die es gibt, ja; Name nein; in_mode gibt es am Plug M Gen3 nicht
    sw = calls["switch:0"]
    assert sw["method"] == "Switch.SetConfig" and sw["params"]["id"] == 0
    assert sw["params"]["config"] == {"initial_state": "restore_last", "auto_off": True, "auto_off_delay": 300.0, "power_limit": 2800}
    # MQTT: Topic mit der alten Gerätekennung bleibt beim neuen Gerät
    assert calls["mqtt"]["params"]["config"] == {"enable": True, "server": "10.0.0.5:1883", "user": "shelly"}
    assert any("MQTT-Passwort" in n for n in p["notes"])
    assert calls["plugs_ui"]["method"] == "PLUGS_UI.SetConfig"
    assert calls["plugs_ui"]["params"]["config"] == {"leds": {"mode": "power", "night_mode": {"enable": True}}}
    assert calls["ble"]["params"]["config"] == {"enable": False, "rpc": {"enable": False}}
    assert calls["cloud"]["params"]["config"] == {"enable": False}  # Server legt das Gerät selbst fest
    # consumption_types: Liste wird auf die Kanalzahl des neuen Geräts gebracht (hier: neu leer → übersprungen)
    assert "ui_data" not in sys_
    assert {"key": "knx", "reason": "gibt es am neuen Gerät nicht"} in p["skipped"]


def test_list_length_follows_new_device():
    old = {"sys": {"ui_data": {"consumption_types": ["light", "", "fan"]}}}
    new = {"sys": {"ui_data": {"consumption_types": ["", ""]}}}
    p = mg.config_patch(old, new)
    assert p["calls"][0]["params"]["config"] == {"ui_data": {"consumption_types": ["light", ""]}}


def test_nothing_to_do():
    assert mg.config_patch(OLD, OLD, OLD_MAC)["calls"] == []


def test_channel_and_device_names():
    assert mg.device_name(OLD) == "Büro Steckdose PC"
    assert mg.channel_names(OLD) == {"switch:0": "Büro Steckdose PC"}


def test_unique_suffix_forms():
    assert mg.unique_suffix(f"{OLD_MAC}-switch:0-power", OLD_MAC) == "switch:0-power"
    assert mg.unique_suffix(f"{OLD_MAC.lower()}-switch:0", OLD_MAC) == "switch:0"
    assert mg.unique_suffix("A1:B2:C3:D4:E5:F6-sys-uptime", OLD_MAC) == "sys-uptime"
    assert mg.unique_suffix(f"{NEW_MAC}-switch:0", OLD_MAC) is None


def test_entity_plan():
    old = [
        {"id": "o1", "entity_id": "switch.buro_steckdose_pc", "unique_id": f"{OLD_MAC}-switch:0", "domain": "switch",
         "name": "PC", "icon": "mdi:desktop-tower", "labels": ["usv"], "disabled_by": None, "hidden_by": None},
        {"id": "o2", "entity_id": "sensor.buro_steckdose_pc_leistung", "unique_id": f"{OLD_MAC}-switch:0-power", "domain": "sensor",
         "disabled_by": None, "hidden_by": "user", "options": {"sensor": {"suggested_display_precision": 0}}},
        {"id": "o3", "entity_id": "binary_sensor.buro_steckdose_pc_cloud", "unique_id": f"{OLD_MAC}-cloud-cloud", "domain": "binary_sensor",
         "disabled_by": "integration", "hidden_by": None},
    ]
    new = [
        {"id": "n1", "entity_id": "switch.shellyplugmg3_0a0b", "unique_id": f"{NEW_MAC}-switch:0", "domain": "switch"},
        {"id": "n2", "entity_id": "sensor.shellyplugmg3_0a0b_power", "unique_id": f"{NEW_MAC}-switch:0-power", "domain": "sensor"},
        {"id": "n4", "entity_id": "sensor.shellyplugmg3_0a0b_temperature", "unique_id": f"{NEW_MAC}-switch:0-temperature", "domain": "sensor"},
    ]
    p = mg.entity_plan(old, new, OLD_MAC, NEW_MAC)
    moves = {m["entity_id"]: m for m in p["moves"]}
    assert moves["switch.buro_steckdose_pc"]["new_entity_id"] == "switch.shellyplugmg3_0a0b"
    assert moves["switch.buro_steckdose_pc"]["overrides"]["icon"] == "mdi:desktop-tower"
    assert moves["switch.buro_steckdose_pc"]["overrides"]["labels"] == ["usv"]
    assert moves["sensor.buro_steckdose_pc_leistung"]["overrides"]["hidden_by"] == "user"
    assert moves["sensor.buro_steckdose_pc_leistung"]["old_id"] == "o2" and moves["sensor.buro_steckdose_pc_leistung"]["new_id"] == "n2"
    assert p["lost"] == [{"entity_id": "binary_sensor.buro_steckdose_pc_cloud", "unique_suffix": "cloud-cloud"}]
    assert p["extra"] == ["sensor.shellyplugmg3_0a0b_temperature"]


def test_device_map():
    old = [{"id": "D1", "key": None}, {"id": "D2", "key": "switch:0"}, {"id": "D3", "key": "switch:1"}]
    new = [{"id": "N1", "key": None}, {"id": "N2", "key": "switch:0"}]
    assert mg.device_map(old, new) == {"D1": "N1", "D2": "N2"}


def test_no_duplicate_methods():
    """Doppelte Methodennamen überschreiben sich stillschweigend (Schritt »_entities« vs. Hilfsfunktion)."""
    import ast
    root = Path(__file__).parents[1]
    for name in ("migration.py", "backups.py", "virtual.py", "reset.py"):
        tree = ast.parse((root / name).read_text())
        for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
            seen = set()
            for fn in cls.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    assert fn.name not in seen, f"{name}: {cls.name}.{fn.name} doppelt"
                    seen.add(fn.name)


def test_script_reliable():
    """Sicherungen vor 0.3.1 lasen Scripts in Zeichen statt Bytes – bei Umlauten und mehreren Teilstücken kaputt."""
    src = (Path(__file__).parents[1] / "backups.py").read_text()
    ns: dict = {}
    exec(src[src.index("def script_reliable"):src.index("REASONS = {")], ns)
    f = ns["script_reliable"]
    assert f({"code": "x" * 5000})                          # reines ASCII: Offsets stimmten
    assert not f({"code": "ä" * 1500})                      # > 2048 Bytes mit Umlauten: unsicher
    assert f({"code": "ä" * 500})                           # ein Teilstück: sicher
    assert f({"code": "ä" * 5000, "v": 2, "complete": True})
    assert not f({"code": "x", "v": 2, "complete": False})


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
