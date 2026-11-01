"""Logging setup shared by every Autopilot module (rotating file + stderr, never stdout)."""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
"""Format used by every Autopilot log handler."""

LOG_MAX_BYTES = 2 * 1024 * 1024
"""Size at which the rotating log file rolls over."""

LOG_BACKUP_COUNT = 5
"""Number of rotated log files kept on disk."""

_configured = False


def data_dir() -> Path:
    """Return the per-user Autopilot data folder, creating it when missing."""
    base = os.getenv("AUTOPILOT_DATA_DIR") or os.path.join(
        os.getenv("LOCALAPPDATA") or str(Path.home()), "IgniteAutopilot"
    )
    path = Path(base)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create data dir %s: %s", path, exc)
        raise
    return path


def configure_logging(level: str | None = None) -> None:
    """Attach the file and stderr handlers to the root logger once per process."""
    global _configured
    if _configured:
        return
    root = logging.getLogger()
    root.setLevel((level or os.getenv("AUTOPILOT_LOG_LEVEL", "INFO")).upper())
    formatter = logging.Formatter(LOG_FORMAT)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    root.addHandler(stderr_handler)
    try:
        log_path = data_dir() / "logs"
        log_path.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path / "autopilot.log", maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        logger.warning("File logging disabled: %s", exc)
    _configured = True


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced Autopilot logger."""
    return logging.getLogger(f"autopilot.{name}")
