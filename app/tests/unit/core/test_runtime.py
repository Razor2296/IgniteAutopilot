"""Packaged app (PyInstaller): one executable runs the window, the engine and every MCP server."""

import logging
import sys

import pytest

from backend.core import runtime
from desktop import autopilot

logger = logging.getLogger(__name__)


def test_module_command_from_source_and_frozen():
    """From source a module runs with `python -m`; frozen, the same exe gets `--run-module`."""
    assert runtime.module_command("server.main", "py.exe", frozen=False) == ["py.exe", "-m", "server.main"]
    assert runtime.module_command("server.main", "Ignite Autopilot.exe", frozen=True) == ["Ignite Autopilot.exe", "--run-module", "server.main"]


def test_engine_command_frozen_uses_engine_flag():
    """The installed app starts its engine with `--engine` (also what Windows autostart runs)."""
    assert runtime.engine_command(frozen=True) == [sys.executable, "--engine"]


def test_engine_command_from_source_prefers_pythonw():
    """From source the engine runs windowless through pythonw when it exists."""
    command = runtime.engine_command(frozen=False)
    assert command[1:] == ["-m", "server.main"] and command[0].lower().endswith(("pythonw.exe", "python.exe"))


def test_registry_args_are_rewritten_only_for_the_frozen_exe():
    """`{python} -m <module>` registry entries become `--run-module` only when the command is this frozen exe."""
    args = ["-m", "mcp_servers.core.workspace_server"]
    assert runtime.frozen_args(sys.executable, args, frozen=True) == ["--run-module", "mcp_servers.core.workspace_server"]
    assert runtime.frozen_args(sys.executable, args, frozen=False) == args
    assert runtime.frozen_args("npx", ["-m", "x"], frozen=True) == ["-m", "x"]


def test_entry_runs_only_autopilot_modules(monkeypatch):
    """`--run-module` refuses anything outside Autopilot's own packages."""
    with pytest.raises(SystemExit):
        autopilot.run_module("os", [])


def test_entry_dispatches_flags(monkeypatch):
    """No flag opens the window; --engine runs server.main; --run-module runs the given server."""
    calls = []
    monkeypatch.setattr(autopilot.runpy, "run_module", lambda module, **kw: calls.append(module))
    for argv in (["x"], ["x", "--engine"], ["x", "--run-module", "mcp_servers.core.email_server"]):
        monkeypatch.setattr(sys, "argv", argv)
        autopilot.main()
    assert calls == ["desktop.launcher", "server.main", "mcp_servers.core.email_server"]
