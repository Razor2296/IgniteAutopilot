"""Shared fixtures: isolated data dir, clean settings cache, test log file."""

import logging
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

RESULTS_DIR = Path(__file__).parent / "unit" / "results"
"""Folder where the pytest run log is written."""


def pytest_configure(config) -> None:
    """Send test logs to `tests/unit/results/pytest_run.log`."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(RESULTS_DIR / "pytest_run.log", mode="w", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point the data dir to a temp folder, disable secrets/RAG and reset cached settings."""
    from backend.core import settings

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
