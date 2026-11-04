"""Steam QR session: token claims, renewal, no unattended sign-in, local QR page (no network)."""

import base64
import json
import logging
import time

import pytest

from mcp_servers.apps import steam_session
from mcp_servers.shared import secure_store

logger = logging.getLogger(__name__)


def _jwt(claims: dict) -> str:
    """Build an unsigned JWT-shaped token with the given claims."""
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"eyJhbGciOiJub25lIn0.{body}.sig"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point the session files to a temp dir."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    return tmp_path


def test_jwt_claims_reads_exp_and_sub():
    """Claims are decoded without verification (only exp/sub are used)."""
    assert steam_session.jwt_claims(_jwt({"exp": 123, "sub": "7656"})) == {"exp": 123, "sub": "7656"}
    assert steam_session.jwt_claims("garbage") == {}


@pytest.mark.asyncio
async def test_no_unattended_login(data_dir):
    """Without a stored session, watchers get '' instead of a browser opening."""
    assert await steam_session.SteamSession().access_token(allow_login=False) == ""


@pytest.mark.asyncio
async def test_valid_token_is_reused(data_dir):
    """A non-expiring access token is returned without network."""
    secure_store.save_json(steam_session.session_path(), {
        "refresh_token": "R", "steamid": "1", "access_token": "A", "access_expires_at": time.time() + 3600,
    })
    assert await steam_session.SteamSession().access_token() == "A"


@pytest.mark.asyncio
async def test_expired_token_is_renewed(data_dir, monkeypatch):
    """An expiring access token is renewed with the refresh token and stored encrypted."""
    secure_store.save_json(steam_session.session_path(), {
        "refresh_token": "R", "steamid": "1", "access_token": "old", "access_expires_at": 0,
    })
    fresh = _jwt({"exp": time.time() + 3600})
    seen = {}

    async def fake_post(path, data):
        """Answer GenerateAccessTokenForApp."""
        seen.update(path=path, data=data)
        return {"access_token": fresh}

    monkeypatch.setattr(steam_session, "_post", fake_post)
    assert await steam_session.SteamSession().access_token(allow_login=False) == fresh
    assert seen["path"].endswith("GenerateAccessTokenForApp") and seen["data"]["refresh_token"] == "R"
    assert fresh.encode() not in steam_session.session_path().read_bytes()
    assert secure_store.load_json(steam_session.session_path())["access_token"] == fresh


def test_qr_page_is_local_svg(data_dir):
    """The QR is rendered locally as inline SVG (the login URL never goes to a third-party QR service)."""
    page = steam_session.write_qr_page("https://s.team/q/1/123").read_text(encoding="utf-8")
    assert "<svg" in page and "qrserver" not in page and 'http-equiv="refresh"' in page
    done = steam_session.write_qr_page("", "Listo", done=True).read_text(encoding="utf-8")
    assert "Listo" in done and "refresh" not in done
