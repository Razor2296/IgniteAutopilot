"""Cloud runtime (Azure Container Apps / Google Cloud Run): token from env, cloud registry, Linux-safe connectors."""

import ast
import json
import logging
from pathlib import Path

import pytest

from backend.core import settings
from server import main as server

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder."""

WINDOWS_ONLY_MODULES = {"winreg", "pythoncom", "win32com", "pyodbc", "webview", "clr", "msvcrt"}
"""Imports that do not exist in the Linux container."""


def test_engine_token_from_env(monkeypatch):
    """AUTOPILOT_ENGINE_TOKEN (Key Vault ref in the cloud) wins over the token file."""
    monkeypatch.setenv("AUTOPILOT_ENGINE_TOKEN", "c" * 43)
    assert server.load_or_create_token() == "c" * 43


def test_short_env_token_fails_closed(monkeypatch):
    """A weak token from the environment stops the engine instead of being accepted."""
    monkeypatch.setenv("AUTOPILOT_ENGINE_TOKEN", "short")
    with pytest.raises(RuntimeError):
        server.load_or_create_token()


def test_registry_selected_by_env(monkeypatch):
    """AUTOPILOT_MCP_REGISTRY switches to the cloud registry (file name only, no path traversal)."""
    monkeypatch.setenv("AUTOPILOT_MCP_REGISTRY", "../../mcp_servers.cloud.json")
    registry = settings.load_mcp_registry()
    assert set(registry["servers"]) == {"email", "memory", "documents"}


def _module_imports(module: str) -> set[str]:
    """Top-level names imported by an app module and, recursively, by the app modules it imports."""
    seen: set[str] = set()
    pending = [module]
    names: set[str] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        path = APP_DIR / (current.replace(".", "/") + ".py")
        if not path.is_file():
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            targets = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            for target in targets:
                names.add(target.split(".")[0])
                if target.startswith(("backend", "mcp_servers", "server")):
                    pending.append(target)
    return names


def test_cloud_connectors_and_engine_import_on_linux():
    """The engine and every connector in the cloud registry avoid Windows-only modules."""
    registry = json.loads((APP_DIR / "config" / "mcp_servers.cloud.json").read_text(encoding="utf-8"))
    modules = ["server.main"] + [spec["args"][-1] for spec in registry["servers"].values()]
    for module in modules:
        bad = _module_imports(module) & WINDOWS_ONLY_MODULES
        assert not bad, f"{module} imports Windows-only {bad}"
