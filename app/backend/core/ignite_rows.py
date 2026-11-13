"""Ignite API `extracted_info` shapes flattened into plain rows.

Ignite API answers (and stores in `ignite.extractions.extracted_info`) {row_1: {Field: {value: ...}}};
older or hand-built payloads may be a list of such maps, `{fields: {...}}` or a flat map. Shared by the
documents MCP server (ignite_client callers) and the engine's Ignite watcher, so it lives in backend/core
and imports nothing but the standard library.
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)


def field_value(value: Any) -> Any:
    """Return the plain value of an extracted field ({value: x, confidence: ...} → x)."""
    if isinstance(value, dict):
        return value.get("value", value.get("valor", ""))
    return value


def normalize_rows(extracted_info: Any) -> list[dict[str, Any]]:
    """Flatten Ignite API `extracted_info` into a list of {field: value} rows (row order kept)."""
    if isinstance(extracted_info, list):
        rows: list[dict[str, Any]] = []
        for item in extracted_info:
            rows.extend(normalize_rows(item))
        return rows
    if not isinstance(extracted_info, dict) or not extracted_info:
        return []
    if all(str(key).lower().startswith("row") and isinstance(value, dict) for key, value in extracted_info.items()):
        def order(key: str) -> int:
            """Numeric order of 'row_12'."""
            digits = "".join(ch for ch in key if ch.isdigit())
            return int(digits) if digits else 0

        return [{name: field_value(v) for name, v in extracted_info[key].items()} for key in sorted(extracted_info, key=order)]
    if "fields" in extracted_info and isinstance(extracted_info["fields"], dict):
        return [{name: field_value(v) for name, v in extracted_info["fields"].items()}]
    return [{name: field_value(v) for name, v in extracted_info.items()}]
