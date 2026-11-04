"""WhatsApp and Zoom MCP servers: deep-link validation and tool risk (no OS launches)."""

import logging

import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.apps import whatsapp_server, zoom_server

logger = logging.getLogger(__name__)


def test_whatsapp_phone_keeps_digits_only():
    """Country-code numbers are normalized to digits."""
    assert whatsapp_server._normalize_phone("+57 300 123 4567") == "573001234567"


def test_whatsapp_phone_rejects_short_numbers():
    """Local short numbers without a country code are rejected."""
    with pytest.raises(whatsapp_server.ToolError):
        whatsapp_server._normalize_phone("12345")


def test_whatsapp_risks():
    """Opening the app is a write; drafting a chat is external."""
    assert resolve_risk(whatsapp_server.OWN_ACCOUNT_WRITE) is Risk.WRITE
    assert resolve_risk(whatsapp_server.EXTERNAL) is Risk.EXTERNAL


def test_zoom_meeting_number_from_url_digits():
    """Meeting ids keep digits even when the user pastes spaces."""
    assert zoom_server._meeting_number("123 4567 8901") == "12345678901"


def test_zoom_meeting_number_rejects_short():
    """IDs under 9 digits are rejected."""
    with pytest.raises(zoom_server.ToolError):
        zoom_server._meeting_number("12345")


@pytest.mark.asyncio
async def test_zoom_join_from_url_parses_web_link(monkeypatch):
    """https://zoom.us/j/<id>?pwd=… becomes a zoommtg join."""
    seen = {}

    async def fake_join(meeting_id, password="", display_name=""):
        """Capture the parsed join arguments."""
        seen.update({"id": meeting_id, "pwd": password, "name": display_name})
        return "ok"

    monkeypatch.setattr(zoom_server, "join_meeting", fake_join)
    result = await zoom_server.join_from_url("https://zoom.us/j/12345678901?pwd=secret")
    assert result == "ok"
    assert seen == {"id": "12345678901", "pwd": "secret", "name": ""}


def test_zoom_risks():
    """Opening Zoom is a write; joining a meeting is external."""
    assert resolve_risk(zoom_server.OWN_ACCOUNT_WRITE) is Risk.WRITE
    assert resolve_risk(zoom_server.EXTERNAL) is Risk.EXTERNAL
