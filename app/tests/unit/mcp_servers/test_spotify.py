"""Spotify MCP server: PKCE, DPAPI token store, refresh, endpoint fallback and tool risk (no network)."""

import base64
import hashlib
import logging
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.media import spotify_server
from mcp_servers.shared import secure_store

logger = logging.getLogger(__name__)


@pytest.fixture
def spotify_env(tmp_path, monkeypatch):
    """Point the token file to a temp dir and configure a fake Client ID."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(spotify_server.auth, "client_id", "client123")
    return tmp_path


def test_pkce_challenge_is_s256_of_verifier():
    """The challenge is the unpadded base64url SHA-256 of the verifier."""
    verifier, challenge = spotify_server.pkce_pair()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected and 43 <= len(verifier) <= 128


def test_authorize_url_has_pkce_and_scopes():
    """The login URL carries client, redirect, S256 challenge, state and playlist scopes."""
    url = spotify_server.authorize_url("cid", "http://127.0.0.1:8766/callback", "chal", "st")
    query = parse_qs(urlparse(url).query)
    assert query["client_id"] == ["cid"] and query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["st"] and "playlist-modify-private" in query["scope"][0]


def test_dpapi_roundtrip(tmp_path):
    """Tokens are encrypted at rest and only readable through DPAPI."""
    path = tmp_path / "token.bin"
    secure_store.save_json(path, {"access_token": "secret-value"})
    assert b"secret-value" not in path.read_bytes()
    assert secure_store.load_json(path) == {"access_token": "secret-value"}


@pytest.mark.asyncio
async def test_cached_token_is_reused(spotify_env):
    """A non-expired token is returned without any network call."""
    secure_store.save_json(spotify_server.token_path(), {"access_token": "A", "refresh_token": "R", "expires_at": time.time() + 600})
    assert await spotify_server.auth.access_token() == "A"


@pytest.mark.asyncio
async def test_expired_token_refreshes_and_keeps_refresh_token(spotify_env, monkeypatch):
    """An expired token is refreshed; the old refresh token survives when Spotify omits a new one."""
    secure_store.save_json(spotify_server.token_path(), {"access_token": "old", "refresh_token": "R1", "expires_at": 0})
    seen = {}

    async def fake_token_request(data):
        """Return a refreshed access token without a new refresh token."""
        seen.update(data)
        return {"access_token": "new", "expires_in": 3600}

    async def no_login():
        """Fail if the flow tries to open the browser."""
        raise AssertionError("login must not run when refresh works")

    monkeypatch.setattr(spotify_server.auth, "_token_request", fake_token_request)
    monkeypatch.setattr(spotify_server.auth, "login", no_login)
    assert await spotify_server.auth.access_token() == "new"
    assert seen["grant_type"] == "refresh_token" and seen["refresh_token"] == "R1"
    assert secure_store.load_json(spotify_server.token_path())["refresh_token"] == "R1"


@pytest.mark.asyncio
async def test_missing_client_id_is_user_safe(tmp_path, monkeypatch):
    """Without a Client ID the error explains what to configure."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(spotify_server.auth, "client_id", "")
    with pytest.raises(spotify_server.ToolError) as info:
        await spotify_server.auth.access_token()
    assert "SPOTIFY-CLIENT-ID" in str(info.value)


@pytest.mark.asyncio
async def test_api_falls_back_when_new_endpoint_is_404(spotify_env, monkeypatch):
    """`/items` 404 retries on the legacy `/tracks` path."""
    secure_store.save_json(spotify_server.token_path(), {"access_token": "A", "refresh_token": "R", "expires_at": time.time() + 600})
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Return 404 for the new path and 201 for the legacy one."""
        calls.append(request.url.path)
        if request.url.path.endswith("/items"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(201, json={"snapshot_id": "s1"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(spotify_server.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    result = await spotify_server.api("POST", "/playlists/p1/items", json={"uris": ["spotify:track:x"]}, fallback="/playlists/p1/tracks")
    assert result == {"snapshot_id": "s1"}
    assert calls == ["/v1/playlists/p1/items", "/v1/playlists/p1/tracks"]


@pytest.mark.parametrize(("error", "should_raise"), [("invalid_client", True), ("invalid_grant", False)])
@pytest.mark.asyncio
async def test_probe_detects_invalid_client(spotify_env, monkeypatch, error, should_raise):
    """`invalid_client` stops the login with a clear message; `invalid_grant` means the app exists."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the probe like Spotify's token endpoint."""
        return httpx.Response(400, json={"error": error})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(spotify_server.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    if should_raise:
        with pytest.raises(spotify_server.ToolError) as info:
            await spotify_server.auth.probe_client()
        assert "Client ID" in str(info.value)
    else:
        await spotify_server.auth.probe_client()


def test_tool_risks_follow_owner_policy():
    """Reads and own-account writes run alone; removals need approval."""
    assert resolve_risk(spotify_server.READ) is Risk.READ
    assert resolve_risk(spotify_server.OWN_ACCOUNT_WRITE) is Risk.WRITE
    assert resolve_risk(spotify_server.DESTRUCTIVE) is Risk.DESTRUCTIVE
