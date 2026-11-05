"""Process commands for source runs and for the PyInstaller build (one `Ignite Autopilot.exe`).

From source, the engine and every MCP server run as `python -m <module>`. Frozen, there is
no `-m`: the same executable dispatches `--engine` and `--run-module <module>` (see
`app/desktop/autopilot.py`), so the registry's `{python} -m <module>` entries keep working unchanged.
"""

import sys
from pathlib import Path

from backend.core.logging_setup import get_logger

logger = get_logger("runtime")

FROZEN = bool(getattr(sys, "frozen", False))
"""True inside the PyInstaller build."""

RUN_MODULE_FLAG = "--run-module"
"""Executable flag that runs a bundled module as `__main__` (frozen replacement for `python -m`)."""

ENGINE_FLAG = "--engine"
"""Executable flag that starts the local engine."""


def module_command(module: str, executable: str | None = None, frozen: bool | None = None) -> list[str]:
    """Command that runs `module` in its own process (`python -m` from source, `--run-module` when frozen)."""
    exe = executable or sys.executable
    if FROZEN if frozen is None else frozen:
        return [exe, RUN_MODULE_FLAG, module]
    return [exe, "-m", module]


def engine_command(frozen: bool | None = None) -> list[str]:
    """Command that starts the engine without a console window (pythonw from source, the GUI exe when frozen)."""
    if FROZEN if frozen is None else frozen:
        return [sys.executable, ENGINE_FLAG]
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    return module_command("server.main", str(pythonw if pythonw.exists() else python), frozen=False)


def frozen_args(command: str, args: list[str], frozen: bool | None = None) -> list[str]:
    """Rewrite registry args `-m <module> …` to `--run-module <module> …` when the command is this frozen exe."""
    is_frozen = FROZEN if frozen is None else frozen
    if is_frozen and Path(command) == Path(sys.executable) and len(args) >= 2 and args[0] == "-m":
        logger.debug("Frozen run of %s", args[1])
        return [RUN_MODULE_FLAG, *args[1:]]
    return args
