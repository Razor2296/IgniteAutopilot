"""Helpers shared by the built-in MCP servers: logging to stderr and root confinement."""

import logging
import os
import sys
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

logger = logging.getLogger(__name__)


class AccessDenied(ToolError, PermissionError):
    """A path outside the workspace roots; its message reaches the model verbatim."""


def setup_server_logging(name: str) -> logging.Logger:
    """Log to stderr only (stdout carries the MCP protocol) and return the server logger."""
    logging.basicConfig(stream=sys.stderr, level=os.getenv("AUTOPILOT_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    return logging.getLogger(f"autopilot.mcp.{name}")


def workspace_roots() -> list[Path]:
    """Return the resolved workspace roots from `AUTOPILOT_WORKSPACE_ROOTS`."""
    roots = []
    for raw in os.getenv("AUTOPILOT_WORKSPACE_ROOTS", "").split(";"):
        if raw.strip():
            try:
                roots.append(Path(raw.strip()).expanduser().resolve())
            except OSError as exc:
                logger.warning("Ignoring workspace root %r: %s", raw, exc)
    return roots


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
