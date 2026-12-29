"""Per-module configuration: every value a module would otherwise hardcode.

- `app/config/modules.json`: one section per module (file stem), any JSON value — timeouts, limits, URLs, file
  names, keyword lists, column mappings, styles, labels. Read fixed values at import with `module_value(section, key)` and
  kept in a documented UPPER_CASE constant below the imports. A per-machine `<data>/modules.json` overrides known
  keys with a value of the same JSON type (anything else is ignored with a warning).
- Use cases inherit shared defaults and add or replace keys in use_cases/<package>/modules.json.
  Pass use_case explicitly for each operation that can serve multiple processes.
- Long texts live in their own files under `app/config/`: prompts (`prompts/**/*.md`), email templates
  (`templates/*.html`) and text tables (`i18n.json`, `reports/*.json`), read with `config_text` /
  `config_json`.

What depends on the environment or the user stays in `autopilot.env` (Settings); only protocol facts, data contracts
and security lists stay in code (listed with their reason in the policy test `CODE_INVARIANTS`).
"""

import json
import logging
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.core.runtime import CONFIG_DIR, data_dir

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


def _machine_values(path: Path) -> dict:
    """Read optional machine settings and migrate legacy names without replacing current keys."""
    if not path.is_file():
        return {}
    try:
        override = _read_table(path)
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring %s: %s", path, exc)
        return {}
    for old, new in config_json("module_aliases.json").items():
        section, key = old.split(".", 1)
        if key in override.get(section, {}):
            destination, field = new.split(".", 1)
            override.setdefault(destination, {}).setdefault(field, override[section].pop(key))
    return override


def _merge_theme(base: dict, changes: dict, path: Path, *, machine: bool) -> dict:
    """Inherit missing colors and reject invalid versioned entries or skip bad local ones."""
    merged = base.copy()
    for name, color in changes.items():
        if name not in base or not isinstance(color, str) or not color.strip():
            if not machine:
                raise ValueError(f"{path}: invalid notifier.email_theme.{name}")
            logger.warning("Ignoring invalid notifier.email_theme.%s in %s", name, path)
            continue
        merged[name] = color
    return merged


def _apply_machine(path: Path, tables: list[dict]) -> None:
    """Apply an override to every eligible table, including legacy keys moved into a case."""
    for section, values in _machine_values(path).items():
        for key, value in values.items():
            matched = False
            for table in tables:
                known = table.get(section, {})
                if key in known and _json_type(value) == _json_type(known[key]):
                    if (section, key) == ("notifier", "email_theme"):
                        known[key] = _merge_theme(known[key], value, path, machine=True)
                    else:
                        known[key] = value
                    matched = True
            if not matched:
                logger.warning("Ignoring %s.%s in %s (unknown key or different type)", section, key, path)


@lru_cache(maxsize=1)
def _module_tables() -> dict:
    """Build independent snapshots from trusted package names and validated machine overrides."""
    try:
        shared = _read_table(CONFIG_DIR / MODULES_FILE)
        tables = {None: shared}
        for path in sorted((CONFIG_DIR / "use_cases").glob(f"*/{MODULES_FILE}")):
            table = deepcopy(shared)
            for section, values in _read_table(path).items():
                target = table.setdefault(section, {})
                for key, value in values.items():
                    if key in target and _json_type(value) != _json_type(target[key]):
                        raise ValueError(f"{path}: wrong type for {section}.{key}")
                    if (section, key) == ("notifier", "email_theme"):
                        target[key] = _merge_theme(target.get(key, {}), value, path, machine=False)
                    else:
                        target[key] = value
            tables[path.parent.name] = table
    except (OSError, ValueError) as exc:
        logger.error("Versioned %s unusable: %s", MODULES_FILE, exc)
        raise RuntimeError(f"Versioned {MODULES_FILE} is missing or invalid: {exc}") from exc
    root = data_dir()
    _apply_machine(root / MODULES_FILE, list(tables.values()))
    for case, table in tables.items():
        if case:
            _apply_machine(root / "use_cases" / case / MODULES_FILE, [table])
    return tables


def load_modules(*, use_case: str | None = None) -> dict[str, dict[str, Any]]:
    """Return the selected configuration or fail on an unknown package."""
    tables = _module_tables()
    if use_case not in tables:
        raise RuntimeError(f"Unknown use case: {use_case}")
    return tables[use_case]


load_modules.cache_clear = _module_tables.cache_clear


def module_value(section: str, key: str, *, use_case: str | None = None) -> Any:
    """Read a shared or case-specific parameter, failing on an undefined key."""
    values = load_modules(use_case=use_case).get(section, {})
    if key not in values:
        raise RuntimeError(f"{MODULES_FILE} has no {section}.{key} for {use_case or 'shared'}")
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
