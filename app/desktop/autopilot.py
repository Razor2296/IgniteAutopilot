"""Entry point of the installed app (`Ignite Autopilot.exe`): window, engine or MCP server.

- no flag: the desktop window (`desktop.launcher`, starts the engine if needed)
- `--engine`: the local engine (Windows autostart uses this)
- `--run-module <module> …`: a bundled module as `__main__` (each MCP server, frozen `python -m`)
"""

import runpy
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
"""Folder holding the `backend`, `server`, `mcp_servers`, `config` and `frontend` packages."""
sys.path.insert(0, str(APP_DIR))

from backend.core.logging_setup import get_logger  # noqa: E402
from backend.core.runtime import ENGINE_FLAG, RUN_MODULE_FLAG  # noqa: E402

logger = get_logger("entry")

ALLOWED_MODULE_PREFIXES = ("mcp_servers.", "server.")
"""Only Autopilot's own modules may be started with --run-module."""


def run_module(module: str, args: list[str]) -> None:
    """Run one of Autopilot's modules as `__main__` with its own argv.

    Raises:
        SystemExit: the module is not one of Autopilot's own.
    """
    if not module.startswith(ALLOWED_MODULE_PREFIXES):
        logger.error("Refused to run module %s", module)
        raise SystemExit(f"Not an Autopilot module: {module}")
    sys.argv = [module, *args]
    runpy.run_module(module, run_name="__main__", alter_sys=True)


def main() -> None:
    """Dispatch on the command-line flags (the window module, with pywebview/pythonnet, loads only in window mode)."""
    if len(sys.argv) >= 3 and sys.argv[1] == RUN_MODULE_FLAG:
        run_module(sys.argv[2], sys.argv[3:])
    elif len(sys.argv) >= 2 and sys.argv[1] == ENGINE_FLAG:
        run_module("server.main", sys.argv[2:])
    else:
        logger.info("Opening the Autopilot window")
        runpy.run_module("desktop.launcher", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
