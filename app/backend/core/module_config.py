"""Per-module configuration: every value a module would otherwise hardcode.

- `app/config/modules.json`: one section per module (file stem), any JSON value — timeouts, limits, URLs, file
  names, keyword lists, column mappings, styles, labels. Read once at import with `module_value(section, key)` and
  kept in a documented UPPER_CASE constant below the imports. A per-machine `<data>/modules.json` overrides known
  keys with a value of the same JSON type (anything else is ignored with a warning).
- Long texts live in their own files under `app/config/`: prompts (`prompts/*.md`), SQL (`sql/*.sql`), email
  templates (`templates/*.html`) and text tables (`i18n.json`, `reports/*.json`), read with `config_text` /
  `config_json`.

What depends on the environment or the user stays in `autopilot.env` (Settings); only protocol facts, data contracts
and security lists stay in code (listed with their reason in the policy test `CODE_INVARIANTS`).
"""

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.core.paths import CONFIG_DIR, data_dir

MODULES_FILE = "modules.json"
"""File name of the per-module table (versioned in app/config, optional override in the data folder)."""

logger = logging.getLogger(__name__)


def _json_type(value: Any) -> str:
    """JSON type name of a value (ints and floats are both 'number'; booleans are not numbers)."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return {str: "string", list: "array", dict: "object"}.get(type(value), "null")


def _read_table(path: Path) -> dict[str, dict[str, Any]]:
    """Parse one modules file into {section: {key: value}}.

    Raises:
        OSError, ValueError: the file cannot be read or is not an object of objects.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(section, dict) for section in data.values()):
        raise ValueError(f"{path.name} must map each module section to an object")
    return data


@lru_cache(maxsize=1)
def load_modules() -> dict[str, dict[str, Any]]:
    """The versioned table merged with the user's override (same keys, same JSON types only).

    Raises:
        RuntimeError: the versioned modules.json is missing or invalid (the build is broken).
    """
    try:
        table = _read_table(CONFIG_DIR / MODULES_FILE)
    except (OSError, ValueError) as exc:
        logger.error("Versioned %s unusable: %s", MODULES_FILE, exc)
        raise RuntimeError(f"app/config/{MODULES_FILE} is missing or invalid: {exc}") from exc
    override_path = data_dir() / MODULES_FILE
    if override_path.is_file():
        try:
            override = _read_table(override_path)
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring the user's %s: %s", MODULES_FILE, exc)
            return table
        for section, values in override.items():
            for key, value in values.items():
                known = table.get(section, {})
                if key in known and _json_type(value) == _json_type(known[key]):
                    known[key] = value
                else:
                    logger.warning("Ignoring %s.%s in the user's %s (unknown key or different type)", section, key, MODULES_FILE)
    return table


def module_value(section: str, key: str) -> Any:
    """One configured value of a module.

    Raises:
        RuntimeError: the key is missing (the build is broken; a policy test checks every reference).
    """
    values = load_modules().get(section, {})
    if key not in values:
        raise RuntimeError(f"{MODULES_FILE} has no {section}.{key}")
    return values[key]


def config_text(relative: str) -> str:
    """A text resource under app/config (prompt, SQL, template), UTF-8.

    Raises:
        RuntimeError: the resource is missing (the build is broken).
    """
    try:
        return (CONFIG_DIR / relative).read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("Config resource %s unreadable: %s", relative, exc)
        raise RuntimeError(f"app/config/{relative} is missing: {exc}") from exc


def config_json(relative: str) -> Any:
    """A JSON resource under app/config (text tables).

    Raises:
        RuntimeError: the resource is missing or invalid (the build is broken).
    """
    try:
        return json.loads(config_text(relative))
    except ValueError as exc:
        logger.error("Config resource %s is not valid JSON: %s", relative, exc)
        raise RuntimeError(f"app/config/{relative} is not valid JSON: {exc}") from exc
