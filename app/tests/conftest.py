"""Shared fixtures: isolated data dir, clean settings cache, rotating test run log."""
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from backend.core import settings

# Logger for the pytest run log
logger = logging.getLogger(__name__)

# Path to the results directory
RESULTS_DIR = Path(__file__).parent / "unit" / "results"
"""Folder where the pytest run log is written."""

# Size at which the test run log rotates
RUN_LOG_MAX_BYTES = 5 * 1024 * 1024
"""Size at which the test run log rotates."""

# Number of rotated test run logs to keep
RUN_LOG_BACKUPS = 3
"""Rotated test run logs kept."""

# Function to configure the pytest run log
def pytest_configure(config) -> None:
    """Send test logs to `tests/unit/results/pytest_run.log` (rotating, like the app logs)."""
    try:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(RESULTS_DIR / "pytest_run.log", maxBytes=RUN_LOG_MAX_BYTES, backupCount=RUN_LOG_BACKUPS, encoding="utf-8")
    except OSError as exc:
        logger.warning("Test run log disabled: %s", exc)
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)

# Fixture to isolate the test environment
@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point the data dir to a temp folder, disable secrets/RAG and reset cached settings.

    Every AUTOPILOT_* variable inherited from the machine (e.g. the user's .env loaded at import, with the language
    switched to English) is removed first, so tests only see the versioned config/autopilot.env plus their own values.
    """
    for name in [name for name in os.environ if name.startswith("AUTOPILOT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AUTOPILOT_RAG_ENABLED", "false")
    monkeypatch.setenv("AUTOPILOT_DISABLE_VAULT", "1")
    for name in settings.SECRET_ENV_TO_VAULT:
        monkeypatch.setenv(name, "")
    settings.get_settings.cache_clear()
    settings.get_secret.cache_clear()
    logger.info("Isolated env at %s", tmp_path)
    yield
    settings.get_settings.cache_clear()
    settings.get_secret.cache_clear()
