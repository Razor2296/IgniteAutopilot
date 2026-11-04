"""Approval policy: risk resolution from MCP annotations and the auto/approval decision."""

import logging

from mcp.types import ToolAnnotations

from backend.core.policy import needs_approval, resolve_risk
from backend.core.schemas import Risk

logger = logging.getLogger(__name__)


def test_read_only_tools_are_read():
    """A read-only annotation resolves to READ."""
    assert resolve_risk(ToolAnnotations(read_only_hint=True)) is Risk.READ


def test_non_destructive_closed_world_is_write():
    """Non-destructive tools that stay local are reversible writes."""
    assert resolve_risk(ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)) is Risk.WRITE


def test_non_destructive_open_world_is_external():
    """Non-destructive tools that reach the outside world (email to others) are EXTERNAL."""
    assert resolve_risk(ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)) is Risk.EXTERNAL


def test_unannotated_tools_are_destructive():
    """Unknown tools are never trusted."""
    assert resolve_risk(None) is Risk.DESTRUCTIVE
    assert resolve_risk(ToolAnnotations()) is Risk.DESTRUCTIVE


def test_registry_override_wins_and_bad_override_is_destructive():
    """A registry override replaces annotations; an invalid one falls back to DESTRUCTIVE."""
    assert resolve_risk(None, "read") is Risk.READ
    assert resolve_risk(ToolAnnotations(read_only_hint=True), "nonsense") is Risk.DESTRUCTIVE


def test_owner_policy_matrix():
    """Reads and reversible writes run alone; destructive/external wait unless approve_for_me."""
    assert not needs_approval(Risk.READ, False)
    assert not needs_approval(Risk.WRITE, False)
    assert needs_approval(Risk.DESTRUCTIVE, False)
    assert needs_approval(Risk.EXTERNAL, False)
    assert not needs_approval(Risk.DESTRUCTIVE, True)
    assert not needs_approval(Risk.EXTERNAL, True)
