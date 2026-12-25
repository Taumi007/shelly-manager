"""Tests für client.py: IPv6 in eckigen Klammern, Thread-Zeitlimits, seitenweises Laden – ohne Netzwerk.

Laufen mit pytest oder direkt: python3 tests/test_client_ipv6.py
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("client", ROOT / "client.py")
c = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(c)

V6 = "fd12:3456:789a:1:1122:3344:5566:7788"


def test_brackets() -> None:
    assert c._base(V6, None) == f"http://[{V6}]"
    assert c._base(f"[{V6}]", 8080) == f"http://[{V6}]:8080"
    assert c._base("10.0.0.5", None) == "http://10.0.0.5"
    assert c._base("shelly.local", 80) == "http://shelly.local"
    assert c.is_ipv6(V6) and c.is_ipv6(f"[{V6}]") and not c.is_ipv6("10.0.0.5") and not c.is_ipv6(None)
    assert c.pick_address(["fe80::1", V6]) == V6 and c.pick_address([V6, "10.0.0.5"]) == "10.0.0.5"
    assert c.pick_address(["fe80::1"]) is None


class _Resp:
    def __init__(self, data):
        self.status, self._data, self.headers = 200, data, {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return self._data


class _Session:
    """Spielt ein Gerät mit 5 Komponenten, je 2 pro Seite; zeichnet URLs und Zeitlimits auf."""

    def __init__(self, fail_first: int = 0):
        self.calls, self.fail = [], fail_first
        self.comps = [{"key": k, "config": {"k": k}, "status": {"s": k}} for k in ("sys", "wifi", "thread", "matter", "switch:0")]

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append((url, json["method"], (json.get("params") or {}).get("offset"), timeout.total))
        if self.fail:
            self.fail -= 1
            raise asyncio.TimeoutError
        if json["method"] == "Shelly.GetComponents":
            off = json["params"]["offset"]
            return _Resp({"result": {"components": self.comps[off:off + 2], "total": len(self.comps), "offset": off}})
        return _Resp({"result": {"ok": True}})


def test_fetch_components_paged() -> None:
    sess = _Session()
    cfg, st = asyncio.run(c.fetch_components(sess, V6))
    assert list(cfg) == ["sys", "wifi", "thread", "matter", "switch:0"] and st["thread"] == {"s": "thread"}
    assert [x[2] for x in sess.calls] == [0, 2, 4]
    assert all(x[0] == f"http://[{V6}]/rpc" and x[3] == c.THREAD_TIMEOUT.total for x in sess.calls)


def test_retry_reads_only_over_thread() -> None:
    sess = _Session(fail_first=1)
    assert asyncio.run(c.rpc(sess, V6, "Thread.GetStatus")) == {"ok": True} and len(sess.calls) == 2
    sess = _Session(fail_first=1)
    try:
        asyncio.run(c.rpc(sess, V6, "Thread.SetConfig", {"config": {}}))
        raise AssertionError("Schreibbefehle dürfen nicht wiederholt werden")
    except c.ShellyError:
        assert len(sess.calls) == 1
    sess = _Session(fail_first=1)
    try:
        asyncio.run(c.rpc(sess, "10.0.0.5", "Shelly.GetStatus"))
        raise AssertionError("über WLAN keine Wiederholung")
    except c.ShellyError:
        assert len(sess.calls) == 1 and sess.calls[0][3] == c.TIMEOUT.total


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
