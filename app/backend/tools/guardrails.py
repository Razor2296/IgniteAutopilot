"""PII guardrails (ported from Ignite Chat's PIIShield): redact personal data and secrets before persisting.

Used before writing long-term memory to Neon, so phone numbers, emails, IDs, card numbers and
API keys typed in a task never reach the shared database. The agent itself still sees the real
values while it works (a task like "add my phone to the CV" must keep working).
"""

import re
from typing import Any

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value

logger = get_logger("guardrails")

EMAIL = re.compile(module_value("guardrails", "email_pattern"))
"""Email addresses."""

SECRET = re.compile(module_value("guardrails", "secret_pattern"))
"""Well-known API key prefixes, database URLs with credentials and bearer tokens."""

LONG_TOKEN = re.compile(module_value("guardrails", "long_token_pattern"))
"""Long mixed letter/digit tokens (generic keys); 32+ chars to spare hashes of normal words."""

CARD = re.compile(module_value("guardrails", "card_pattern"))
"""Candidate card numbers (13–19 digits); confirmed with the Luhn check."""

PHONE = re.compile(module_value("guardrails", "phone_pattern"))
"""Mobile numbers of the configured country (default Peru: 9xx xxx xxx, with or without +51) and international numbers with +."""

NATIONAL_ID = re.compile(module_value("guardrails", "national_id_pattern"))
"""National ID of the configured country (default Peru's DNI: a standalone 8-digit number)."""

LABELS = module_value("guardrails", "labels")
"""Replacement text per kind of personal data."""


def _luhn_ok(candidate: str) -> bool:
    """True when the digits pass the Luhn checksum (real card numbers do)."""
    digits = [int(ch) for ch in candidate if ch.isdigit()]
    total = 0
    for index, digit in enumerate(reversed(digits)):
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return len(digits) >= 13 and total % 10 == 0


def redact(text: str) -> tuple[str, dict[str, int]]:
    """Return `text` with secrets, emails, cards, phones and IDs replaced, plus counts per kind."""
    counts: dict[str, int] = {}
    if not text:
        return text, counts

    def sub(pattern: re.Pattern, kind: str, value: str, check: Any = None) -> str:
        """Replace one kind of match (optionally validated by `check`) and count it."""
        def replace(match: re.Match) -> str:
            """Replacement for one match."""
            if check is not None and not check(match.group(0)):
                return match.group(0)
            counts[kind] = counts.get(kind, 0) + 1
            return LABELS[kind]
        return pattern.sub(replace, value)

    result = sub(SECRET, "secret", text)
    result = sub(EMAIL, "email", result)
    result = sub(CARD, "card", result, _luhn_ok)
    result = sub(PHONE, "phone", result)
    result = sub(NATIONAL_ID, "id", result)
    result = sub(LONG_TOKEN, "secret", result)
    return result, counts


def redact_value(value: Any) -> Any:
    """Redact every string inside nested dicts/lists (numbers and keys are left untouched)."""
    if isinstance(value, str):
        return redact(value)[0]
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    return value


def redact_for_memory(content: str, title: str, meta: dict[str, Any] | None) -> tuple[str, str, dict[str, Any]]:
    """Redact the content, title and meta of a memory before it is stored; logs what was removed (never the values)."""
    clean_content, counts = redact(content)
    clean_title, title_counts = redact(title)
    for kind, count in title_counts.items():
        counts[kind] = counts.get(kind, 0) + count
    if counts:
        logger.info("PII redacted before memory: %s", ", ".join(f"{kind}={count}" for kind, count in sorted(counts.items())))
    return clean_content, clean_title, redact_value(meta or {})
