"""Shared normalization for extracted document fields."""

import logging
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from backend.core.module_config import module_value

logger = logging.getLogger(__name__)

DATE_FORMATS = tuple(module_value("reconciliation", "date_formats"))
"""Accepted date formats, tried in order (day-first, as in Ignite API templates)."""

EMPTY_VALUES = frozenset(module_value("reconciliation", "empty_values"))
"""Values Ignite API (or people) use for a missing field."""

def clean(value: Any, empty_values=EMPTY_VALUES) -> str:
    """Return the text of a field, '' for Ignite API's NO_ENCONTRADO and similar."""
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in empty_values else text


def parse_amount(value: Any, empty_values=EMPTY_VALUES) -> float | None:
    """Parse '1.234,56', '1,234.56', 'S/ 2,500.00', '(150.00)' or numbers; None when not a number."""
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    text = clean(value, empty_values)
    if not text or "%" in text:
        return None
    negative = text.startswith("(") and text.endswith(")") or text.lstrip().startswith("-")
    digits = re.sub(r"[^0-9,\.]", "", text)
    if not re.search(r"\d", digits):
        return None
    if "," in digits and "." in digits:
        decimal = "," if digits.rfind(",") > digits.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        digits = digits.replace(thousands, "").replace(decimal, ".")
    elif "," in digits:
        head, _, tail = digits.rpartition(",")
        digits = digits.replace(",", "") if len(tail) == 3 and head.replace(",", "").isdigit() else head.replace(",", "") + "." + tail
    elif digits.count(".") > 1:
        head, _, tail = digits.rpartition(".")
        digits = head.replace(".", "") + "." + tail
    try:
        amount = float(digits)
    except ValueError:
        logger.debug("Not an amount: %r", text)
        return None
    return -amount if negative else amount


def parse_date(value: Any, formats=DATE_FORMATS, empty_values=EMPTY_VALUES) -> date | None:
    """Parse a date in the usual day-first formats (also datetime objects)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean(value, empty_values)
    if not text:
        return None
    text = text.split("T")[0].split(" ")[0]
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            logger.debug("Date %r does not match %s", text, fmt)
            continue
    return None
