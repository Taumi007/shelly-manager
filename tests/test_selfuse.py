"""Tests für selfuse.py (Profilwahl und Eigenverbrauch) – ohne Home Assistant.

Laufen mit pytest oder direkt: python3 tests/test_selfuse.py
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).parents[1]
_pkg = types.ModuleType("su_pkg")
_pkg.__path__ = [str(ROOT)]
sys.modules["su_pkg"] = _pkg
for name in ("selfuse_profiles", "selfuse"):
    spec = importlib.util.spec_from_file_location(f"su_pkg.{name}", ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
su = sys.modules["su_pkg.selfuse"]
profiles = sys.modules["su_pkg.selfuse_profiles"]

PLUG_CFG = {"ble": {"enable": False}, "plugs_ui": {"leds": {"mode": "off"}},
            "sys": {"device": {"eco_mode": False}}, "wifi": {"ap": {"enable": False}, "sta": {"enable": True}}}
PLUG_ST = {"wifi": {"sta_ip": "x"}, "switch:0": {"output": True}}


def test_plug_exact() -> None:
    fl = su.device_flags(PLUG_CFG, PLUG_ST)
    assert fl == {"wlan"}
    p = su.profile("SNPL-00112EU", fl)
    assert p["match"] == "exact" and p["standby"] == 0.573 and p["on"] == 0.87
    assert su.power(p, PLUG_ST) == 0.87
    assert su.power(p, {"switch:0": {"output": False}}) == 0.573


def test_plug_eco_bt_led() -> None:
    cfg = {**PLUG_CFG, "ble": {"enable": True}, "plugs_ui": {"leds": {"mode": "power"}},
           "sys": {"device": {"eco_mode": True}}}
    p = su.profile("SNPL-00112EU", su.device_flags(cfg, PLUG_ST))
    assert p["variant"] == "bt+eco+led+wlan" and p["standby"] == 0.428


def test_pro4pm_alias_multi() -> None:
    cfg = {"ble": {"rpc": {"enable": False}}, "eth": {"enable": True}, "ui": {"idle_brightness": 30},
           "sys": {"device": {"eco_mode": False}}, "wifi": {"ap": {"enable": False}, "sta": {"enable": True}}}
    st = {"ble": {"flags": ["advertising"]}, "eth": {"ip": None}, "wifi": {"sta_ip": "x"},
          "switch:0": {"output": True}, "switch:1": {"output": True}, "switch:2": {"output": False}}
    fl = su.device_flags(cfg, st)
    assert fl == {"wlan", "bt", "disp50"}
    p = su.profile("SPSW-104PE16EU", fl)
    assert p["match"] == "exact" and p["note"] and p["multi"]
    assert su.power(p, st) == round(1.088 + 2 * 0.448, 3)


def test_pro3em_lan() -> None:
    cfg = {"eth": {"enable": True}, "wifi": {"sta": {"enable": False}}, "ble": {"enable": False}}
    st = {"eth": {"ip": "x"}, "wifi": {"status": "disconnected"}}
    p = su.profile("SPEM-003CEBEU", su.device_flags(cfg, st))
    assert p["variant"] == "lan" and p["standby"] == 0.93


def test_other_and_nearest() -> None:
    # Plus 1PM mit WLAN+BT ohne Eco: »andere Kombinationen«
    p = su.profile("SNSW-001P16EU", {"wlan", "bt"})
    assert p["match"] == "other" and p["standby"] == 0.78
    # 1 Mini Gen4 hat kein »other«: nächstliegende Variante, bei Gleichstand die höhere
    p = su.profile("S4SW-001X8EU", {"wlan", "bt"})
    assert p["match"] == "nearest" and p["standby"] == 0.655


def test_estimate_and_unknown() -> None:
    p = su.profile("SNSN-0024X", {"wlan"})
    assert p["estimate"] and p["standby"] == 1.0 and p["source"] == "manufacturer_max"
    assert su.attributes(p, set(), None)["estimate"] is True
    assert su.profile("S3SN-0U12A", set()) is None  # H&T: kein Profil
    assert su.profile(None, set()) is None


def test_all_profiles_valid() -> None:
    for key, spec in profiles.POWERCALC.items():
        assert spec["variants"], key
        for fl, sb, on, ch in spec["variants"]:
            assert 0 < sb < 3, key
            assert fl is None or set(fl) <= set(su.ALL_FLAGS), (key, fl)
            assert su.profile(key, set(fl or ())) is not None


def test_object_id() -> None:
    slug = lambda t: t.lower().replace("ü", "u").replace(" ", "_")  # noqa: E731 – vereinfachtes slugify
    assert su.object_id("Schlafzimmer", "Mac DSP", slug) == "schlafzimmer_mac_dsp_eigenverbrauch"
    assert su.object_id("Schlafzimmer", "Schlafzimmer Mac DSP", slug) == "schlafzimmer_mac_dsp_eigenverbrauch"
    assert su.object_id(None, "Wandschalter Tür", slug) == "wandschalter_tur_eigenverbrauch"
    assert su.object_id("Bad", "", slug) is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
