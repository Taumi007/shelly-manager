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


def test_find_ip6_via_matter():
    """Nicht erreichbares Gerät: Adressen der Shelly-Knoten im Matter-Server durchprobieren, MAC muss passen."""
    import asyncio
    nodes = {"d1": 1, "d2": 2}
    addrs = {1: ["fe80::1", "fd00::a"], 2: ["fd00::b", "192.168.1.9"]}
    _stub("homeassistant.components")
    _stub("homeassistant.components.matter")
    _stub("homeassistant.components.matter.helpers",
          get_node_from_device_entry=lambda hass, dev: types.SimpleNamespace(node_id=nodes[dev.id]))
    devs = {i: types.SimpleNamespace(id=i, identifiers={("matter", i)}, manufacturer="Shelly") for i in nodes}
    devs["x"] = types.SimpleNamespace(id="x", identifiers={("hue", "x")}, manufacturer="Signify")

    async def get_ips(node_id):
        return addrs[node_id]
    probed = []

    async def probe(session, ip):
        probed.append(ip)
        return {"mac": "AABBCCDDEEFF"} if ip == "fd00::b" else {"mac": "000000000000"}
    th.client.probe = probe
    th.dr.async_get = lambda hass: types.SimpleNamespace(devices=devs)
    a = _assist()
    a.m = types.SimpleNamespace(data={"discovered": {}}, session=None)
    a._matter = lambda: types.SimpleNamespace(matter_client=types.SimpleNamespace(get_node_ip_addresses=get_ips))
    try:
        assert asyncio.run(a._find_ip6("AABBCCDDEEFF")) == "fd00::b"
        assert "fe80::1" not in probed and "192.168.1.9" not in probed
        assert asyncio.run(a._find_ip6("112233445566")) is None
    finally:
        th.dr.async_get = lambda hass: DevReg()


def test_set_host_adds_missing_entry():
    """Gerät nicht (mehr) in der Shelly-Integration: »IPv6 übernehmen« legt es über den Einrichtungsablauf an."""
    import asyncio
    calls = []

    class Flow:
        async def async_init(self, domain, context, data=None):
            calls.append(("init", domain, context["source"]))
            return {"type": "form", "flow_id": "f1"}

        async def async_configure(self, flow_id, data):
            calls.append(("configure", data))
            return {"type": "create_entry"}

    async def probe(session, ip):
        return {"mac": "AABBCCDDEEFF"}
    th.client.probe = probe
    a = _assist()
    a.m = types.SimpleNamespace(session=None)
    a._entry = lambda mac: None
    a.hass.config_entries.flow = Flow()
    assert asyncio.run(a._set_host_host("AABBCCDDEEFF", {"host": "[fd00::b]"})) == "fd00::b (neu angelegt)"
    assert calls == [("init", "shelly", "user"), ("configure", {"host": "fd00::b", "port": 80})]
