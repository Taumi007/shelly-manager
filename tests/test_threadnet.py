"""Tests für threadnet.py (Thread-Datensatz, IPv6-Auswahl, Schritte des Assistenten) – ohne Home Assistant.

Laufen mit pytest oder direkt: python3 tests/test_threadnet.py
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("threadnet", ROOT / "threadnet.py")
tn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tn)

# Beispiel-Datensatz aus der Shelly-API-Doku (Thread.SetConfig)
DATASET = ("0e080000000000010000000300000f35060004001fffe0020811111111222222220708fdad70bfe5aa15dd05100011223344"
           "5566778899aabbccddeeff030e4f70656e54687265616444656d6f010212340410445f2b5ca6f2a93a55ce570a70efeecb0c"
           "0402a0f7f8")


def test_parse_dataset() -> None:
    ds = tn.parse_dataset(DATASET)
    assert ds["network_name"] == "OpenThreadDemo"
    assert ds["channel"] == 15
    assert ds["pan_id"] == 0x1234
    assert ds["ext_pan_id"] == "1111111122222222"
    assert ds["mesh_local_prefix"] == "fdad:70bf:e5aa:15dd::/64"
    assert ds["has_key"] is True
    assert "key" not in ds and "00112233" not in str(ds)  # Netzwerkschlüssel wird nicht herausgegeben
    assert tn.parse_dataset(None) == {} and tn.parse_dataset("zz") == {}


def test_routable_ip6() -> None:
    addrs = ["fd12:3456:789a:1:1122:3344:5566:7788", "fdad:70bf:e5aa:15dd:99aa:bbcc:ddee:ff00", "fe80:0:0:0:a1b2:c3d4:e5f6:1234"]
    assert tn.routable_ip6(addrs, "fdad:70bf:e5aa:15dd::/64") == ["fd12:3456:789a:1:1122:3344:5566:7788"]
    assert tn.same_ip("[FD12:3456:789A:1:1122:3344:5566:7788]", "fd12:3456:789a:1:1122:3344:5566:7788")
    assert not tn.same_ip("10.0.0.1", None)


def _ids(r):
    return {s["id"]: s["state"] for s in r["steps"]}


def test_assess_wifi_device_ready_to_switch() -> None:
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": True, "thread_cfg": {"enable": False},
                   "thread_status": {"status": "disabled"}, "ha_dataset": tn.parse_dataset(DATASET),
                   "matter_loaded": True, "matter_cfg": {"enable": False}, "entry_host": "10.0.0.5"})
    s = _ids(r)
    assert s["firmware"] == "done" and s["dataset"] == "done" and s["join"] == "todo"
    assert "host" not in s and s["matter"] == "todo" and not r["ready"]


def test_assess_thread_device_done() -> None:
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": True, "thread_cfg": {"enable": True},
                   "thread_status": {"status": "router", "network_name": "OpenThreadDemo", "pan_id": 0x1234},
                   "ha_dataset": tn.parse_dataset(DATASET), "matter_loaded": True, "matter_cfg": {"enable": True},
                   "matter_status": {"num_fabrics": 1}, "matter_device": {"name": "Test"},
                   "entry_host": "fd12:3456:789a:1:1122:3344:5566:7788"})
    assert all(v == "done" for v in _ids(r).values()) and r["ready"] and r["same_network"]


def test_assess_other_network_and_no_firmware() -> None:
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": True, "thread_cfg": {"enable": True},
                   "thread_status": {"status": "child", "network_name": "Fremd"}, "ha_dataset": tn.parse_dataset(DATASET),
                   "entry_host": "10.0.0.5"})
    s = _ids(r)
    assert s["join"] == "warning" and s["host"] == "todo" and s["matter"] == "optional"
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": True, "thread_cfg": None, "ha_dataset": {}})
    s = _ids(r)
    assert s["firmware"] == "todo" and s["dataset"] == "blocked" and s["join"] == "pending"
    r = tn.assess({"model_id": "SNSW-001X16EU", "reachable": True, "thread_cfg": None})
    assert _ids(r) == {"model": "blocked"}


def test_variant_and_alternative() -> None:
    assert tn.variant("Mini1PMG4TH") == "thread" and tn.variant("Mini1PMG4ZB") == "zigbee"
    assert tn.variant("Mini1PMG4", "Shelly Mini 1 PM Gen4 with Matter") == "matter"
    # Gerät auf Thread-Firmware: sys.alt bietet nur Matter und Zigbee an (wie beim Testgerät)
    alt = {"Mini1PMG4": {"name": "Shelly Mini 1 PM Gen4", "desc": "with Matter", "stable": {"version": "2.2.2"}},
           "Mini1PMG4ZB": {"name": "Shelly Mini 1 PM Gen4", "desc": "with Zigbee", "stable": {"version": "2.2.2"}}}
    assert tn.thread_alternative({}, alt) is None
    # WLAN-Firmware: Thread-Variante herunterladbar (nur Beta)
    alt2 = {"Mini1PMG4TH": {"name": "Shelly Mini 1 PM Gen4", "desc": "with Thread", "beta": {"version": "2.3.0-beta2"}}}
    a = tn.thread_alternative(None, alt2)
    assert a["method"] == "Shelly.InstallAlt" and a["params"] == {"app": "Mini1PMG4TH", "stage": "beta"}
    assert a["version"] == "2.3.0-beta2"
    # nur im Flash: umschalten statt herunterladen; steht sie auch in sys.alt, lädt das Webinterface neu
    a = tn.thread_alternative({"Mini1PMG4TH": "Matter over Thread"}, {})
    assert a["method"] == "Shelly.SetAlternative" and a["params"] == {"name": "Mini1PMG4TH"}
    assert tn.thread_alternative({"Mini1PMG4TH": "x"}, alt2)["method"] == "Shelly.InstallAlt"
    # die laufende Variante zählt nicht
    assert tn.thread_alternative({"Mini1PMG4TH": "x"}, alt2, current="Mini1PMG4TH") is None
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": True, "thread_cfg": None, "thread_alt": a, "ha_dataset": {}})
    assert {x["id"]: x["action"] for x in r["steps"]}["firmware"] == "firmware"


def test_back_alternatives() -> None:
    # sys.alt eines Mini 1PM Gen4 auf der Thread-Firmware (Mini1PMG4TH)
    alt = {"Mini1PMG4": {"name": "Shelly Mini 1 PM Gen4", "desc": "Shelly Mini 1 PM Gen4 with Matter",
                         "beta": {"version": "2.3.0-beta1"}, "stable": {"version": "2.2.2"}},
           "Mini1PMG4ZB": {"name": "Shelly Mini 1 PM Gen4", "desc": "Shelly Mini 1 PM Gen4 with Zigbee",
                           "stable": {"version": "2.2.2"}}}
    alts = tn.alternatives({}, alt)
    m, z = tn.pick(alts, "matter"), tn.pick(alts, "zigbee")
    assert m["params"] == {"app": "Mini1PMG4", "stage": "stable"} and m["version"] == "2.2.2"
    assert z["method"] == "Shelly.InstallAlt" and z["params"] == {"app": "Mini1PMG4ZB", "stage": "stable"}
    assert tn.pick(alts, "thread") is None
    # ListAlternatives liefert auch die laufende Variante mit – sie wird ausgelassen
    alts = tn.alternatives({"Mini1PMG4TH": "Thread", "Mini1PMG4ZB": "Zigbee"}, alt, current="Mini1PMG4TH")
    assert {a["app"] for a in alts} == {"Mini1PMG4", "Mini1PMG4ZB"}
    assert tn.pick(alts, "zigbee")["method"] == "Shelly.InstallAlt"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)


def test_assess_unreachable_found_on_thread() -> None:
    """Im Webinterface auf Thread umgestellt: alte IPv4 tot, aber per IPv6 gefunden → Adresse übernehmen anbieten."""
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": False, "found_host": "fd12::1",
                   "ha_dataset": tn.parse_dataset(DATASET)})
    reach = next(x for x in r["steps"] if x["id"] == "reach")
    assert reach["state"] == "todo" and reach["action"] == "set_host" and "fd12::1" in reach["text"]


def test_assess_unreachable_offers_manual_ip6() -> None:
    r = tn.assess({"model_id": "S4SW-001P8EU", "reachable": False, "ha_dataset": tn.parse_dataset(DATASET)})
    reach = next(x for x in r["steps"] if x["id"] == "reach")
    assert reach["state"] == "blocked" and reach["action"] == "set_host"
