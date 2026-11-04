"""PII guardrails (ported from Ignite Chat's PIIShield): redact personal data and secrets before persisting.

Used before writing long-term memory to Neon, so phone numbers, emails, IDs, card numbers and
API keys typed in a task never reach the shared database. The agent itself still sees the real
values while it works (a task like "add my phone to the CV" must keep working).
"""

import re
from typing import Any

from backend.core.logging_setup import get_logger

logger = get_logger("guardrails")

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
"""Email addresses."""

SECRET = re.compile(
    r"\b(?:sk-(?:ant-)?[A-Za-z0-9_\-]{16,}|xai-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_\-]{20,}|npg_[A-Za-z0-9]{8,}|gh[pousr]_[A-Za-z0-9]{20,})"
    r"|(?:postgres(?:ql)?|mysql|mssql)://[^\s:@/]+:[^\s@/]+@\S+"
    r"|\bBearer\s+[A-Za-z0-9._\-]{20,}"
)
"""Well-known API key prefixes, database URLs with credentials and bearer tokens."""

LONG_TOKEN = re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{32,}\b")
"""Long mixed letter/digit tokens (generic keys); 32+ chars to spare hashes of normal words."""

CARD = re.compile(r"\b(?:\d[ \-]?){12,18}\d\b")
"""Candidate card numbers (13–19 digits); confirmed with the Luhn check."""

PHONE = re.compile(r"(?<![\w/])(?:\+\d{1,3}[\s\-]?)?(?:\(\d{1,4}\)[\s\-]?)?9\d{2}[\s\-]?\d{3}[\s\-]?\d{3}(?!\w)|\+\d{1,3}[\s\-]?\d{2,4}(?:[\s\-]?\d{2,4}){2,3}(?!\w)")
"""Peruvian mobiles (9xx xxx xxx, with or without +51) and international numbers with a + prefix."""

NATIONAL_ID = re.compile(r"(?<![\w.,/\-])\d{8}(?![\w.,/\-])")
"""Peruvian DNI: a standalone 8-digit number."""

LABELS = {"secret": "[REDACTED_KEY]", "email": "[REDACTED_EMAIL]", "card": "[REDACTED_CARD]", "phone": "[REDACTED_PHONE]", "id": "[REDACTED_ID]"}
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
