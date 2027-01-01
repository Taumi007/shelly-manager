"""Tests für fallback.py (Konfiguration, Hue-Sensoren, Script-Bau) – ohne Home Assistant.

Laufen mit pytest oder direkt: python3 tests/test_fallback.py
"""

from __future__ import annotations

import asyncio
import enum
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _stub(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


class _State(enum.Enum):
    LOADED = "loaded"


_stub("homeassistant")
_stub("homeassistant.config_entries", ConfigEntryState=_State)
_stub("homeassistant.core", Event=object, callback=lambda f: f)
_stub("homeassistant.helpers", device_registry=None, entity_registry=None)
_stub("homeassistant.helpers.event", async_track_time_interval=lambda *a, **k: None,
      async_call_later=lambda *a, **k: None, async_track_state_change_event=lambda *a, **k: None)
_stub("aiohttp", ClientSession=None, ClientError=Exception, ClientTimeout=lambda **k: None)
_pkg = _stub("sm_pkg")
_pkg.__path__ = [str(ROOT)]


class ShellyError(Exception):
    pass


_stub("sm_pkg.client", ShellyError=ShellyError, rpc=None)
_spec = importlib.util.spec_from_file_location("sm_pkg.fallback", ROOT / "fallback.py")
fb = importlib.util.module_from_spec(_spec)
sys.modules["sm_pkg.fallback"] = fb
_spec.loader.exec_module(fb)


class Entry:
    state = _State.LOADED
    title = "Bridge"
    data = {"host": "10.0.0.2", "api_key": "KEY"}


class Hass:
    class config_entries:  # noqa: N801
        @staticmethod
        def async_entries(domain):
            return [Entry()] if domain == "hue" else []

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class Manager:
    def __init__(self):
        self.hass = Hass()
        self.data = {}
        self._unsubs = []
        self.saved = 0

    def collect_one(self, mac):
        return {"AA": {"host": "10.0.0.5"}}.get(mac)

    def _save(self):
        self.saved += 1


def make() -> fb.Fallback:
    return fb.Fallback(Manager())


BUTTON = {"type": "hue_button", "inputs": [], "targets": [{"kind": "local", "channel": 0}], "scenes": [],
          "sensor": {"v1": "/sensors/12", "name": "Dimmer"}}
MOTION = {"type": "hue_motion", "targets": [{"kind": "shelly", "mac": "AA", "channel": 1}], "off_after": 90, "dark": True,
          "sensor": {"v1": "/sensors/30", "light_v1": "/sensors/31", "name": "Melder"}}


def test_compile_sensors():
    f = make()
    f.cfg["M"] = {"enabled": True, "bindings": [BUTTON, MOTION]}
    cfg = f.compile("M")
    assert cfg["hue"] == "https://10.0.0.2/api/KEY/"
    assert [b["t"] for b in cfg["b"]] == ["hb", "hm"] and cfg["b"][0]["i"] == []
    assert cfg["hs"] == [{"b": 0, "id": "12", "m": "b"}, {"b": 1, "id": "31", "m": "l"},
                         {"b": 1, "id": "30", "m": "m", "off": 90, "ll": "31"}]
    assert cfg["b"][1]["g"] == [{"k": "y", "ip": "10.0.0.5", "ch": 1}]


def test_compile_without_sensor_fails():
    f = make()
    f.cfg["M"] = {"enabled": True, "bindings": [{**BUTTON, "sensor": None}]}
    try:
        f.compile("M")
    except fb.FallbackError as err:
        assert "Hue-Sensor" in str(err)
    else:
        raise AssertionError("FallbackError erwartet")


def test_sensor_module_only_when_needed():
    f = make()
    templates = fb.Fallback._templates()
    f.cfg["A"] = {"enabled": True, "bindings": [{"type": "single", "inputs": [0], "targets": [{"kind": "local", "channel": 0}]}]}
    plain, _ = f.build(templates, f.compile("A"))
    assert "hsTick" not in plain and "__CFG__" not in plain
    f.cfg["B"] = {"enabled": True, "bindings": [BUTTON]}
    code, digest = asyncio.run(f.script("B"))
    assert "hsTick" in code and len(digest) == 12


def test_save_keeps_state():
    f = make()
    f.cfg["M"] = {"enabled": True, "bindings": [], "always": True, "prev_ws": {"enable": False}, "script_id": 3}

    async def deploy(mac):
        return {"deployed": True}
    f.deploy = deploy
    asyncio.run(f.save("M", [BUTTON]))
    assert f.cfg["M"]["always"] is True and f.cfg["M"]["prev_ws"] == {"enable": False} and f.cfg["M"]["script_id"] == 3
    assert f.cfg["M"]["bindings"] == [BUTTON]


def test_sync_redeploys_on_change_and_logs_errors():
    f = make()
    f.cfg["M"] = {"enabled": True, "bindings": [BUTTON], "script_id": 1, "hash": "old"}
    done = []

    async def deploy(mac):
        done.append(mac)
    f.deploy = deploy
    asyncio.run(f._sync("M"))
    assert done == ["M"]
    # gleicher Stand → nichts
    f.cfg["M"]["hash"] = asyncio.run(f.script("M"))[1]
    asyncio.run(f._sync("M"))
    assert done == ["M"]
    # Ziel ohne IP bricht den Abgleich nicht ab
    f.cfg["M"]["bindings"] = [{**BUTTON, "targets": [{"kind": "shelly", "mac": "GONE", "channel": 0}]}]
    asyncio.run(f._sync("M"))
    assert done == ["M", "M"]


def test_hue_sensors():
    out = {
        "device": [
            {"id": "d1", "metadata": {"name": "Schlafzimmer Dimmer"}, "product_data": {"product_name": "Hue dimmer switch"},
             "services": [{"rtype": "button", "rid": "b1"}, {"rtype": "button", "rid": "b2"}, {"rtype": "device_power", "rid": "p"}]},
            {"id": "d2", "metadata": {"name": "Sensor"}, "product_data": {"product_name": "Hue motion sensor"},
             "services": [{"rtype": "motion", "rid": "m1"}, {"rtype": "light_level", "rid": "l1"}]},
            {"id": "d3", "metadata": {"name": "Lampe"}, "services": [{"rtype": "light", "rid": "x"}]},
        ],
        "button": [{"id": "b1", "id_v1": "/sensors/5"}, {"id": "b2", "id_v1": "/sensors/5"}],
        "motion": [{"id": "m1", "id_v1": "/sensors/7"}],
        "light_level": [{"id": "l1", "id_v1": "/sensors/8"}],
    }
    res = fb._hue_sensors(out, {"d2": "Küche"})
    assert [(s["kind"], s["v1"], s["name"]) for s in res] == [("motion", "/sensors/7", "Küche Sensor"),
                                                             ("button", "/sensors/5", "Schlafzimmer Dimmer")]
    assert res[0]["light_v1"] == "/sensors/8" and res[1]["buttons"] == 2


def test_script_simulation():
    subprocess.run(["node", str(ROOT / "tests" / "sim_fallback_sensors.js")], check=True, capture_output=True)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)


def _handover_env(f, motion_state):
    """Timer und Zustands-Listener von HA nachbauen; gibt (timers, listeners, offs) zurück."""
    timers, listeners, offs = [], [], []
    fb.async_call_later = lambda hass, delay, cb: (timers.append([delay, cb]), lambda: timers.clear())[1]
    fb.async_track_state_change_event = lambda hass, ents, cb: (listeners.append(cb), lambda: listeners.clear())[1]
    f._motion_entity = lambda hue_id: "binary_sensor.melder"
    f.hass.states = types.SimpleNamespace(get=lambda e: types.SimpleNamespace(state=motion_state))

    async def test_action(mac, n, action):
        offs.append((mac, n, action))
    f.test_action = test_action
    f.cfg["M"] = {"enabled": True, "bindings": [{**MOTION, "sensor": {**MOTION["sensor"], "id": "hue-dev"}}]}
    return timers, listeners, offs


def test_handover_motion_on_leaves_it_to_ha():
    f = make()
    timers, listeners, offs = _handover_env(f, "on")
    f._adopt("M", 0, 40)
    assert not timers and not listeners and not f._handover


def test_handover_switches_off_after_rest_time():
    f = make()
    timers, listeners, offs = _handover_env(f, "off")
    f._adopt("M", 0, 40)
    assert timers[0][0] == 40 and listeners
    asyncio.run(timers[0][1]())
    assert offs == [("M", 0, "off")] and not f._handover and not listeners


def test_handover_without_rest_uses_off_after():
    f = make()
    timers, _, _ = _handover_env(f, "off")
    f._adopt("M", 0, -1)
    assert timers[0][0] == 90


def test_handover_new_motion_cancels_timer():
    f = make()
    timers, listeners, offs = _handover_env(f, "off")
    f._adopt("M", 0, 40)
    listeners[0](types.SimpleNamespace(data={"new_state": types.SimpleNamespace(state="on")}))
    assert not timers and not listeners and not f._handover and not offs
