"""User-facing engine text in English and Spanish (errors in the window, activity log, emails).

The language is the profile language (`AUTOPILOT_LANGUAGE`): the installer writes it from the
language picked at install time and the window's Personalizar toggle changes it. Text meant only
for the model (tool results, the system prompt) stays in English; the model answers in the user's language.
"""

from typing import Any

from backend.core.logging_setup import get_logger
from backend.core.module_config import config_json, module_value
from backend.core.settings import get_settings, save_user_setting

logger = get_logger("i18n")

SUPPORTED_LANGUAGES = tuple(module_value("i18n", "supported_languages"))
"""Languages the window, the engine messages and the installer offer."""

DEFAULT_LANGUAGE = module_value("i18n", "default_language")
"""Fallback when the profile language is not supported."""

MESSAGES: dict[str, dict[str, str]] = config_json("i18n.json")
"""Every user-facing engine message, keyed by language then message id."""


def current_language() -> str:
    """Return the profile language when supported, else the default."""
    language = (get_settings().profile.language or "").strip().lower()[:2]
    return language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def set_language(language: str) -> str:
    """Make `language` the profile language (window, engine messages, agent replies, voice) and return it.

    Raises:
        ValueError: the language is not supported.
        OSError: the user `.env` could not be written.
    """
    language = (language or "").strip().lower()
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError(f"unsupported language {language!r}")
    save_user_setting("AUTOPILOT_LANGUAGE", language)
    return language


def tr(key: str, **values: Any) -> str:
    """Return message `key` in the user's language, formatted with `values` (English, then the key, as fallbacks)."""
    return tr_language(current_language(), key, **values)


def tr_language(language: str, key: str, **values: Any) -> str:
    """Translate a message in the language selected for the current artifact."""
    template = MESSAGES.get(language, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key)
    if template is None:
        logger.warning("Missing message %s", key)
        return key
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError) as exc:
        logger.warning("Message %s could not be formatted: %s", key, exc)
        return template
