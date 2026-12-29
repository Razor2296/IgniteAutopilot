"""Helpers shared by the built-in MCP servers: logging to stderr and root confinement."""

import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from backend.core.logging_setup import LOG_LEVEL_ENV, quiet_third_party_loggers
from backend.core.runtime import DATA_DIR_ENV
from backend.processors.attachments import granted_roots

WORKSPACE_ROOTS_ENV = "AUTOPILOT_WORKSPACE_ROOTS"
"""Env var with the ';'-separated folders the servers may read and edit (set by the host)."""

logger = logging.getLogger(__name__)


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
"""Windows flag for every console child (powershell, cmd /c start): no CMD window ever pops up."""


class AccessDenied(ToolError, PermissionError):
    """A path outside the workspace roots; its message reaches the model verbatim."""


def setup_server_logging(name: str) -> logging.Logger:
    """Log to stderr only (stdout carries the MCP protocol) and return the server logger."""
    logging.basicConfig(stream=sys.stderr, level=os.getenv(LOG_LEVEL_ENV, "INFO"), format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    quiet_third_party_loggers()
    return logging.getLogger(f"autopilot.mcp.{name}")


def server_data_dir() -> Path:
    """Autopilot's data folder for this MCP server (read on each call: tests and the host set it per process)."""
    return Path(os.getenv(DATA_DIR_ENV, "."))


def backup_file(path: Path) -> str:
    """Copy an existing file to `<data>/backups/<date>/` and return the backup path ('' when the file is new).

    Raises:
        OSError: the backup could not be written (callers must not overwrite without it).
    """
    if not path.is_file():
        return ""
    folder = server_data_dir() / "backups" / datetime.now().strftime("%Y%m%d")
    target = folder / f"{datetime.now().strftime('%H%M%S_%f')}_{path.name}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    except OSError as exc:
        logger.error("Backup of %s failed: %s", path, exc)
        raise
    return str(target)


def configured_roots() -> list[Path]:
    """Return the resolved workspace roots from `AUTOPILOT_WORKSPACE_ROOTS`."""
    roots = []
    for raw in os.getenv(WORKSPACE_ROOTS_ENV, "").split(";"):
        if raw.strip():
            try:
                roots.append(Path(raw.strip()).expanduser().resolve())
            except OSError as exc:
                logger.warning("Ignoring workspace root %r: %s", raw, exc)
    return roots


def workspace_roots() -> list[Path]:
    """Return the configured roots plus the uploads folder and every path the user attached (read on each call)."""
    roots = configured_roots()
    return roots + [path for path in granted_roots() if path not in roots]


def confine(path: str, roots: list[Path] | None = None) -> Path:
    """Resolve `path` and require it to live inside a workspace root (raises AccessDenied)."""
    roots = roots if roots is not None else workspace_roots()
    try:
        target = Path(path).expanduser().resolve()
    except OSError as exc:
        raise AccessDenied(f"invalid path {path!r}: {exc}") from exc
    for root in roots:
        if target == root or root in target.parents:
            return target
    logger.warning("Access denied outside roots: %s", target)
    raise AccessDenied(f"{target} is outside the allowed folders: {', '.join(str(r) for r in roots) or '(none configured)'}")
