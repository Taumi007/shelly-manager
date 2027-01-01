"""Zigbee2MQTT-Erkennung im Thread-Assistenten (ohne Home Assistant, Registry nachgebaut)."""
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _stub(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


class Dev:
    def __init__(self, *idents):
        self.identifiers = set(idents)


REG = {"mqtt1": [Dev(("mqtt", "zigbee2mqtt_0xaabbccfffeddeeff"))], "other": [Dev(("mqtt", "x"))]}


class DevReg:
    def async_get_device(self, **k):  # veraltet – darf nicht mehr benutzt werden
        raise AssertionError("async_get_device(identifiers=…) ist veraltet")


_dr = types.SimpleNamespace(async_get=lambda hass: DevReg(),
                            async_entries_for_config_entry=lambda reg, eid: REG.get(eid, []))
_stub("homeassistant")
_stub("homeassistant.core", callback=lambda f: f)
_stub("homeassistant.helpers", device_registry=_dr)
_pkg = _stub("tm_pkg")
_pkg.__path__ = [str(ROOT)]
_stub("tm_pkg.client", ShellyError=Exception)
_spec = importlib.util.spec_from_file_location("tm_pkg.thread", ROOT / "thread.py")
th = importlib.util.module_from_spec(_spec)
sys.modules["tm_pkg.thread"] = th
_spec.loader.exec_module(th)


class Hass:
    class config_entries:  # noqa: N801
        @staticmethod
        def async_entries(domain):
            return [types.SimpleNamespace(entry_id="mqtt1")] if domain == "mqtt" else []


def _assist():
    a = th.ThreadAssist.__new__(th.ThreadAssist)
    a.hass = Hass()
    return a


def test_ieee():
    assert th.ThreadAssist._ieee("AABBCCDDEEFF") == "0xaabbccfffeddeeff"


def test_z2m_has():
    a = _assist()
    assert a._z2m_has("AABBCCDDEEFF") is True
    assert a._z2m_has("112233445566") is False
