"""Processing statistics of one document: every Ignite API or Gemini call made while it is processed.

`collecting()` opens a collector for the current task (a context variable, so concurrent documents never mix); the
clients call `record(...)` after each request with tokens, durations and the outcome; the payment flow saves the
collected rows to `ignite_flow.processing_stats`. Outside a collector `record` does nothing.
"""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger(__name__)

_records: ContextVar[list[dict[str, Any]] | None] = ContextVar("processing_usage", default=None)
"""Rows collected for the document being processed (None outside a collector)."""


@contextmanager
def collecting() -> Iterator[list[dict[str, Any]]]:
    """Collect the processing rows of the calls made inside the block; yields the list being filled."""
    token = _records.set([])
    try:
        yield _records.get()
    finally:
        _records.reset(token)


def started() -> float:
    """A start mark for `record` (monotonic clock)."""
    return time.monotonic()


def _int(value: Any) -> int | None:
    """An integer count, or None when the service did not report it."""
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        logger.debug("Ignoring non-numeric usage value %r", value)
        return None


def record(step: str, service: str, start: float, *, provider: str = "", model: str = "", input_tokens: Any = None,
           output_tokens: Any = None, total_tokens: Any = None, service_seconds: Any = None, error: str = "") -> None:
    """Add one call to the current collector (no-op outside one). Totals default to input + output when both are known."""
    rows = _records.get()
    if rows is None:
        return
    inputs, outputs, total = _int(input_tokens), _int(output_tokens), _int(total_tokens)
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    try:
        service_ms = int(float(service_seconds) * 1000) if service_seconds not in (None, "") else None
    except (TypeError, ValueError):
        logger.debug("Ignoring non-numeric service duration %r", service_seconds)
        service_ms = None
    rows.append({
        "step": step, "service": service, "provider": provider or "", "model": model or "",
        "status": "error" if error else "ok", "error": error[:500],
        "input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
        "duration_ms": int((time.monotonic() - start) * 1000), "service_duration_ms": service_ms,
    })
