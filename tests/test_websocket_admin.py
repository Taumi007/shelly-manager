"""Jeder WebSocket-Befehl des Managers darf nur von Admins aufgerufen werden.

Geprüft per AST, ohne Home Assistant zu laden: jede Funktion mit @websocket_command
braucht auch @require_admin (das Panel selbst ist schon nur für Admins)."""
import ast
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _name(dec: ast.expr) -> str:
    node = dec.func if isinstance(dec, ast.Call) else dec
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _commands(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = {_name(d) for d in node.decorator_list}
            if "websocket_command" in names:
                yield node.name, "require_admin" in names


def test_all_commands_require_admin():
    found = [c for p in ROOT.glob("*.py") for c in _commands(p)]
    assert len(found) > 50, "Befehle nicht gefunden – AST-Prüfung kaputt?"
    missing = [name for name, admin in found if not admin]
    assert not missing, f"ohne require_admin: {missing}"
