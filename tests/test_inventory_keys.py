"""Entity-Kennungen → Kanal (inventory.ENT_RE / GEN1_RE), ohne Home Assistant zu laden."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
_src = ast.parse((ROOT / "inventory.py").read_text(encoding="utf-8"))
_RE = {t.id: re.compile(n.value.args[0].value) for n in _src.body if isinstance(n, ast.Assign)
       for t in n.targets if isinstance(t, ast.Name) and t.id in ("ENT_RE", "GEN1_RE")}


def key(uid: str):
    if m := _RE["ENT_RE"].search(uid):
        return m.group(1), m.group(2) or ""
    if m := _RE["GEN1_RE"].search(uid):
        return f"{'switch' if m.group(1) == 'relay' else 'light'}:{m.group(2)}", m.group(3) or ""
    return None


def test_gen2():
    assert key("AABBCCDDEEFF-switch:0") == ("switch:0", "")
    assert key("AABBCCDDEEFF-switch:1-power") == ("switch:1", "power")


def test_gen1():
    assert key("AABBCCDDEEFF-relay_0") == ("switch:0", "")
    assert key("AABBCCDDEEFF-light_0") == ("light:0", "")
    assert key("AABBCCDDEEFF-relay_1-power") == ("switch:1", "power")


def test_other():
    assert key("AABBCCDDEEFF-sys-uptime") is None
