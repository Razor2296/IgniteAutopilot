"""Runtime commands and paths: the `app/` folder, its versioned `config/` and the per-user data folder.

Lowest layer of the backend (no Autopilot imports), so logging, settings and tuning can all use it.
"""

import logging
import os
import sys
from pathlib import Path

DATA_DIR_ENV = "AUTOPILOT_DATA_DIR"
"""Env var with Autopilot's data folder (default %LOCALAPPDATA%\\IgniteAutopilot; the host passes it to every MCP server)."""

LOCAL_APPDATA_ENV = "LOCALAPPDATA"
"""Windows per-user application data folder (home folder elsewhere)."""

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[2]
"""The `app/` folder (backend, server, mcp_servers, frontend, config)."""

CONFIG_DIR = APP_DIR / "config"
"""Folder with the versioned non-secret configuration (autopilot.env, tuning.json, MCP registries)."""

DATA_FOLDER_NAME = "IgniteAutopilot"
"""Name of the per-user data folder under %LOCALAPPDATA%."""


def data_dir() -> Path:
    """Return the per-user Autopilot data folder, creating it when missing.

    Raises:
        OSError: the folder cannot be created.
    """
    base = os.getenv(DATA_DIR_ENV) or os.path.join(os.getenv(LOCAL_APPDATA_ENV) or str(Path.home()), DATA_FOLDER_NAME)
    path = Path(base)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create data dir %s: %s", path, exc)
        raise
    return path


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
