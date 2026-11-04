"""Apple Music MCP: developer JWT, missing keys, storefront helper and tool risk (no network)."""

import logging
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.media import apple_music_server

logger = logging.getLogger(__name__)


def _ephemeral_p8() -> tuple[str, str]:
    """Return (key_id, pem) for an ephemeral ES256 key used only in tests."""
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return "TESTKEY1", pem


def test_normalize_private_key_accepts_literal_newlines():
    """Key Vault often stores the .p8 with escaped newlines; we expand them."""
    raw = "-----BEGIN PRIVATE KEY-----\\nABC\\n-----END PRIVATE KEY-----"
    assert "\nABC\n" in apple_music_server.normalize_private_key(raw)


def test_developer_token_is_es256_jwt():
    """The MusicKit developer token is an ES256 JWT with iss/iat/exp and kid header."""
    key_id, pem = _ephemeral_p8()
    token = apple_music_server.developer_token("TEAM123", key_id, pem, now=1_700_000_000)
    header = jwt.get_unverified_header(token)
    claims = jwt.decode(token, options={"verify_signature": False})
    assert header["alg"] == "ES256" and header["kid"] == key_id
    assert claims["iss"] == "TEAM123" and claims["iat"] == 1_700_000_000
    assert claims["exp"] == 1_700_000_000 + apple_music_server.TOKEN_TTL_SECONDS


@pytest.mark.asyncio
async def test_missing_keys_are_user_safe(tmp_path, monkeypatch):
    """Without MusicKit secrets the error names the Key Vault entries to create."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(apple_music_server.auth, "team_id", "")
    monkeypatch.setattr(apple_music_server.auth, "key_id", "")
    monkeypatch.setattr(apple_music_server.auth, "private_key", "")
    with pytest.raises(apple_music_server.ToolError) as info:
        await apple_music_server.auth.credentials()
    message = str(info.value)
    assert "APPLE-MUSIC-TEAM-ID" in message and "APPLE-MUSIC-PRIVATE-KEY" in message


def test_auth_page_embeds_state_and_token():
    """The MusicKit HTML carries the developer token and CSRF state."""
    html = apple_music_server._auth_page("dev.jwt.token", "state-xyz").decode("utf-8")
    assert "dev.jwt.token" in html and "state-xyz" in html and "MusicKit.configure" in html


def test_tool_risks_follow_owner_policy():
    """Reads and library writes run alone; removals need approval."""
    assert resolve_risk(apple_music_server.READ) is Risk.READ
    assert resolve_risk(apple_music_server.OWN_ACCOUNT_WRITE) is Risk.WRITE
    assert resolve_risk(apple_music_server.DESTRUCTIVE) is Risk.DESTRUCTIVE


def test_song_line_formats_artist_and_title():
    """Catalog songs render as Artist — Title (id)."""
    line = apple_music_server._song_line({
        "id": "123",
        "attributes": {"artistName": "A", "name": "Song"},
    })
    assert line == "A — Song (123)"


def test_token_path_uses_data_dir(tmp_path, monkeypatch):
    """Encrypted tokens live under AUTOPILOT_DATA_DIR."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    assert apple_music_server.token_path() == Path(tmp_path) / "apple_music_token.bin"
