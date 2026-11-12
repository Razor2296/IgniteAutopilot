"""Technical tuning: timeouts, limits, batch sizes, retries and the reconciliation scoring table.

Values live in the versioned `app/config/tuning.json` (one section per module, numbers only) and can be overridden
per machine by `<data>/tuning.json` (same shape, only the keys to change). What depends on the environment or the
user (models, URLs, hosts, schedules, flags) stays in `autopilot.env`; user-facing text lives in i18n; protocol facts
and security floors stay as documented constants in the code. Modules read their values once, at import.
"""

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.core.paths import CONFIG_DIR, data_dir

TUNING_FILE = "tuning.json"
"""File name of the tuning table (versioned in app/config, optional override in the data folder)."""

logger = logging.getLogger(__name__)


def _read(path: Path) -> dict[str, Any]:
    """Parse one tuning file into {section: {key: value}}.

    Raises:
        OSError, ValueError: the file cannot be read or is not an object of objects.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(section, dict) for section in data.values()):
        raise ValueError(f"{path.name} must map each section to an object of numbers")
    return data


@lru_cache(maxsize=1)
def load_tuning() -> dict[str, dict[str, Any]]:
    """The versioned table merged with the user's override (unknown sections or keys in the override are ignored).

    Raises:
        RuntimeError: the versioned tuning.json is missing or invalid (the build is broken).
    """
    try:
        table = _read(CONFIG_DIR / TUNING_FILE)
    except (OSError, ValueError) as exc:
        logger.error("Versioned %s unusable: %s", TUNING_FILE, exc)
        raise RuntimeError(f"app/config/{TUNING_FILE} is missing or invalid: {exc}") from exc
    override_path = data_dir() / TUNING_FILE
    if override_path.is_file():
        try:
            override = _read(override_path)
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring the user's %s: %s", TUNING_FILE, exc)
            return table
        for section, values in override.items():
            for key, value in values.items():
                if key in table.get(section, {}) and _is_number(value):
                    table[section][key] = value
                else:
                    logger.warning("Ignoring %s.%s in the user's %s (unknown key or not a number)", section, key, TUNING_FILE)
    return table


def _is_number(value: Any) -> bool:
    """True for an int or float (booleans are not numbers here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def tuning(section: str, key: str) -> Any:
    """One tuning value.

    Raises:
        RuntimeError: the key is missing or not a number (the build is broken; a policy test checks every reference).
    """
    value = load_tuning().get(section, {}).get(key)
    if not _is_number(value):
        raise RuntimeError(f"{TUNING_FILE} has no numeric {section}.{key}")
    return value
