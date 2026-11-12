"""Where Autopilot lives on disk: the `app/` folder, its versioned `config/` and the per-user data folder.

Lowest layer of the backend (no Autopilot imports), so logging, settings and tuning can all use it.
"""

import logging
import os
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
