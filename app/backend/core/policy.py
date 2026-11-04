"""Approval policy: which tool calls run on their own and which wait for the user.

Owner policy (2026-11-01): reads, watching, notifying the user and reversible
writes run alone; destructive actions (delete, DB writes, arbitrary commands)
and external actions (email to third parties, payments, posting) need approval
unless "Approve for me" is on for that run.
"""

from mcp.types import ToolAnnotations

from backend.core.logging_setup import get_logger
from backend.core.schemas import Risk

logger = get_logger("policy")

AUTO_RISKS = frozenset({Risk.READ, Risk.WRITE})
"""Risk levels that never need approval."""


def resolve_risk(annotations: ToolAnnotations | None, override: str | None = None) -> Risk:
    """Return the risk of a tool from a registry override, else its MCP annotations.

    Unannotated tools are treated as destructive: an unknown tool is never trusted.
    """
    if override:
        try:
            return Risk(override)
        except ValueError:
            logger.warning("Unknown risk override %r; treating tool as destructive", override)
            return Risk.DESTRUCTIVE
    if annotations is None:
        return Risk.DESTRUCTIVE
    if annotations.read_only_hint:
        return Risk.READ
    if annotations.destructive_hint is False:
        return Risk.EXTERNAL if annotations.open_world_hint else Risk.WRITE
    return Risk.DESTRUCTIVE


def needs_approval(risk: Risk, approve_for_me: bool) -> bool:
    """Return True when a call of this risk must wait for the user."""
    if risk in AUTO_RISKS:
        return False
    return not approve_for_me
