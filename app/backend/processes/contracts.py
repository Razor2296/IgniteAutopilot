"""Shared process interfaces and optional delivery policies."""

from dataclasses import dataclass
from typing import Protocol

from backend.core.logging_setup import get_logger

logger = get_logger(__name__)


class ProcessHandler(Protocol):
    """Minimum interface for a process that interprets MCP results."""

    MODULE_ID: str
    TOOLS: frozenset[str]

    def interpret(self, text: str, arguments: dict) -> tuple[dict, dict]:
        """Return action fields and UI event fields for a successful tool."""
        ...


@dataclass(frozen=True)
class DeliveryPolicy:
    """Queue identity and transitions superseded by or blocking an event."""

    key: str
    supersedes: tuple[str, ...] = ()
    blocked_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class EmailContent:
    """Process content for the shared notification layout."""

    title: str
    paragraph: str
    metrics: dict[str, int]
    documents_html: str
    documents_text: str
    pill_state: str | None = None
