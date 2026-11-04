"""Steam MCP server: config errors, store formatting helpers and tool risk (no network)."""

import logging

import httpx
import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.apps import steam_server

logger = logging.getLogger(__name__)


def test_missing_api_key_is_user_safe(monkeypatch):
    """Without STEAM-API-KEY the error points at the Key Vault entry."""
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    with pytest.raises(steam_server.ToolError) as info:
        steam_server._api_key()
    assert "STEAM-API-KEY" in str(info.value)


def test_missing_steam_id_is_user_safe(monkeypatch):
    """Without STEAM-ID and no signed-in client, the error says how to fix it."""
    monkeypatch.setenv("STEAM_ID", "")
    monkeypatch.setattr(steam_server, "active_steam_id", lambda: "")
    with pytest.raises(steam_server.ToolError) as info:
        steam_server._steam_id()
    assert "STEAM-ID" in str(info.value)


def test_steam_id_falls_back_to_signed_in_client(monkeypatch):
    """Without STEAM-ID the account signed in to the local Steam client is used."""
    monkeypatch.setenv("STEAM_ID", "")
    monkeypatch.setattr(steam_server, "active_steam_id", lambda: "76561198000000001")
    assert steam_server._steam_id() == "76561198000000001"


def test_active_steam_id_converts_account_id(monkeypatch):
    """The registry's 32-bit ActiveUser becomes a SteamID64."""

    class _Key:
        """Context manager standing in for an open registry key."""

        def __enter__(self):
            """Return itself."""
            return self

        def __exit__(self, *args):
            """Nothing to close."""
            return False

    monkeypatch.setattr(steam_server.winreg, "OpenKey", lambda *a, **k: _Key())
    monkeypatch.setattr(steam_server.winreg, "QueryValueEx", lambda key, name: (39734273, 4))
    assert steam_server.active_steam_id() == str(steam_server.STEAM_ID64_BASE + 39734273)
    monkeypatch.setattr(steam_server.winreg, "QueryValueEx", lambda key, name: (0, 4))
    assert steam_server.active_steam_id() == ""


def test_steam_id_rejects_non_digits(monkeypatch):
    """Vanity URLs are not accepted as STEAM-ID; resolve_vanity exists for that."""
    monkeypatch.setenv("STEAM_ID", "myVanity")
    with pytest.raises(steam_server.ToolError):
        steam_server._steam_id()


def test_tool_risks_follow_owner_policy():
    """Reads and launches run alone; buy/store need approval (external)."""
    assert resolve_risk(steam_server.READ) is Risk.READ
    assert resolve_risk(steam_server.OWN_ACCOUNT_WRITE) is Risk.WRITE
    assert resolve_risk(steam_server.EXTERNAL) is Risk.EXTERNAL


@pytest.mark.asyncio
async def test_search_store_formats_results(monkeypatch):
    """Store search rows include name, price and appid."""

    async def fake_get(url, params=None):
        """Return one storesearch hit without touching the network."""
        assert "storesearch" in url
        return {
            "items": [{
                "name": "Portal",
                "id": 400,
                "price": {"final": 999, "currency": "USD"},
                "platforms": {"windows": True, "mac": True, "linux": True},
            }],
        }

    monkeypatch.setattr(steam_server, "steam_get", fake_get)
    text = await steam_server.search_store("portal", limit=5)
    assert "Portal" in text and "appid 400" in text and "9.99 USD" in text


@pytest.mark.asyncio
async def test_steam_get_maps_http_errors(monkeypatch):
    """Transport failures become a ToolError, never an uncaught exception."""

    class Boom:
        """AsyncClient stand-in that fails on enter."""

        async def __aenter__(self):
            """Raise like a dead network."""
            raise httpx.ConnectError("offline")

        async def __aexit__(self, *args):
            """Nothing to clean up."""
            return False

    monkeypatch.setattr(steam_server.httpx, "AsyncClient", lambda **kw: Boom())
    with pytest.raises(steam_server.ToolError) as info:
        await steam_server.steam_get("https://example.invalid/")
    assert "Steam" in str(info.value)


def test_steam_exe_returns_none_when_missing(monkeypatch):
    """When the registry has no Steam install, steam_exe returns None."""

    def no_key(*args, **kwargs):
        """Simulate a missing registry key."""
        raise OSError("missing")

    monkeypatch.setattr(steam_server.winreg, "OpenKey", no_key)
    assert steam_server.steam_exe() is None
