"""Logging setup shared by every Autopilot module (rotating file + stderr, never stdout)."""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from backend.core.paths import data_dir
from backend.core.tuning import tuning

LOG_LEVEL_ENV = "AUTOPILOT_LOG_LEVEL"
"""Env var with the log level of the engine and the MCP servers (default INFO)."""

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
"""Format used by every Autopilot log handler."""

LOG_MAX_BYTES = tuning("logging_setup", "log_max_bytes")
"""Size at which the rotating log file rolls over."""

LOG_BACKUP_COUNT = tuning("logging_setup", "log_backup_count")
"""Number of rotated log files kept on disk."""

QUIET_LOGGERS = ("httpx", "httpcore")
"""Third-party loggers capped at WARNING: their INFO lines carry full URLs, and some APIs (Steam) put keys in the query."""

_configured = False


def quiet_third_party_loggers() -> None:
    """Cap noisy HTTP client loggers at WARNING so request URLs (and any key in them) never reach a log."""
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging(level: str | None = None) -> None:
    """Attach the file and stderr handlers to the root logger once per process."""
    global _configured
    if _configured:
        return
    root = logging.getLogger()
    root.setLevel((level or os.getenv(LOG_LEVEL_ENV, "INFO")).upper())
    quiet_third_party_loggers()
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
