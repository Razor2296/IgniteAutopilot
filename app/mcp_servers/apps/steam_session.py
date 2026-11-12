"""Steam account session for write actions (wishlist, cart) through Steam's QR sign-in.

The user approves the sign-in in the Steam mobile app (Steam Guard) by scanning a QR code
rendered locally; Autopilot never sees the password. The refresh and access tokens are
stored encrypted with DPAPI and the access token is renewed with
`IAuthenticationService/GenerateAccessTokenForApp`. Read-only callers (watchers) use
`access_token(allow_login=False)` so they never open a browser unattended.
"""

import asyncio
import base64
import html
import json
import logging
import time
import webbrowser
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import segno
from mcp.server.mcpserver.exceptions import ToolError

from backend.core.module_config import module_value
from mcp_servers.shared.common import server_data_dir
from mcp_servers.shared.secure_store import load_json, save_json

logger = logging.getLogger("autopilot.mcp.steam.session")

API = module_value("steam_session", "api")
"""Steam Web API host (service methods accept `access_token`)."""

PLATFORM_STEAM_CLIENT = 1
"""EAuthTokenPlatformType for a desktop client: its refresh token renews via GenerateAccessTokenForApp."""

DEVICE_NAME = module_value("steam_session", "device_name")
"""Name shown in the user's Steam account under authorized devices."""

LOGIN_TIMEOUT_SECONDS = module_value("steam_session", "login_timeout_seconds")
"""How long the sign-in waits for the user to approve the QR in the Steam app."""

ACCESS_TOKEN_MARGIN_SECONDS = module_value("steam_session", "access_token_margin_seconds")
"""Renew the access token when it expires within this window."""

HTTP_TIMEOUT_SECONDS = module_value("steam_session", "http_timeout_seconds")
"""Timeout of one Steam service call."""

QR_PAGE_REFRESH_SECONDS = module_value("steam_session", "qr_page_refresh_seconds")
"""Auto-refresh of the local QR page (Steam rotates the challenge while waiting)."""

ERESULT_OK = 1
"""Steam's success code in the `x-eresult` response header."""


def session_path() -> Path:
    """Return the encrypted Steam session file in the Autopilot data dir."""
    return server_data_dir() / "steam_session.bin"


def qr_page_path() -> Path:
    """Return the local HTML page that shows the sign-in QR."""
    return server_data_dir() / "steam_login.html"


def jwt_claims(token: str) -> dict[str, Any]:
    """Decode a Steam JWT payload without verifying it (only to read `exp` and `sub`)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as exc:
        logger.warning("Unreadable Steam token claims: %s", exc)
        return {}


def write_qr_page(challenge_url: str, message: str = "", done: bool = False) -> Path:
    """Render the QR (or the final message) into a self-refreshing local HTML page."""
    path = qr_page_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    refresh = "" if done else f'<meta http-equiv="refresh" content="{QR_PAGE_REFRESH_SECONDS}">'
    body = (
        f"<h2>{html.escape(message)}</h2>"
        if done else
        "<h2>Conecta Steam con Ignite Autopilot</h2>"
        "<p>Abre la app <b>Steam</b> en tu celular → <b>Steam Guard</b> → ícono de QR, escanea este código y aprueba.</p>"
        f"<div style='background:#fff;display:inline-block;padding:16px;border-radius:12px'>{segno.make(challenge_url, error='m').svg_inline(scale=7)}</div>"
        "<p style='color:#8f98a0'>Autopilot no ve tu contraseña. Puedes revocar el acceso en Steam → Autorizar dispositivos.</p>"
    )
    page = (
        f"<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>{refresh}<title>Steam · Ignite Autopilot</title></head>"
        f"<body style='font-family:Segoe UI,sans-serif;background:#1b2838;color:#c7d5e0;padding:40px;text-align:center'>{body}</body></html>"
    )
    try:
        path.write_text(page, encoding="utf-8")
    except OSError as exc:
        logger.error("Cannot write the Steam sign-in page: %s", exc)
        raise ToolError(f"No pude preparar la página de inicio de sesión de Steam: {exc}") from exc
    return path


async def _post(path: str, data: dict[str, Any]) -> dict[str, Any]:
    """POST a form to a Steam service method and return `response` (raises ToolError on failure)."""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(f"{API}/{path}/v1/", data=data)
    except httpx.HTTPError as exc:
        logger.error("Steam service %s unreachable: %s", path, exc)
        raise ToolError(f"No se pudo contactar Steam: {exc}") from exc
    eresult = response.headers.get("x-eresult", str(ERESULT_OK))
    if response.status_code == 401:
        raise PermissionError(path)
    if response.status_code >= 400 or eresult != str(ERESULT_OK):
        logger.error("Steam service %s -> HTTP %s eresult %s", path, response.status_code, eresult)
        raise ToolError(f"Steam rechazó {path.split('/')[-1]} (HTTP {response.status_code}, código {eresult}).")
    try:
        return (response.json() or {}).get("response") or {}
    except ValueError as exc:
        logger.warning("Steam service %s returned non-JSON: %s", path, exc)
        return {}


class SteamSession:
    """Holds and renews the user's Steam tokens."""

    def __init__(self) -> None:
        """Create the lock that serializes sign-in and renewal."""
        self._lock = asyncio.Lock()

    def stored(self) -> dict[str, Any]:
        """Return the stored session (empty when not connected)."""
        return load_json(session_path()) or {}

    def connected(self) -> bool:
        """True when a refresh token is stored."""
        return bool(self.stored().get("refresh_token"))

    def _store(self, data: dict[str, Any]) -> dict[str, Any]:
        """Persist the session encrypted, with the access-token expiry."""
        data["access_expires_at"] = float(jwt_claims(data.get("access_token", "")).get("exp", 0))
        save_json(session_path(), data)
        return data

    async def login(self) -> dict[str, Any]:
        """Run the QR sign-in: show the QR locally, wait for approval in the Steam app, store tokens."""
        begin = await _post("IAuthenticationService/BeginAuthSessionViaQR", {
            "device_friendly_name": DEVICE_NAME, "platform_type": PLATFORM_STEAM_CLIENT,
        })
        client_id, request_id = begin.get("client_id"), begin.get("request_id")
        if not (client_id and request_id and begin.get("challenge_url")):
            raise ToolError("Steam no inició la sesión por QR. Vuelve a intentarlo en un minuto.")
        page = write_qr_page(begin["challenge_url"])
        Thread(target=webbrowser.open, args=(page.as_uri(),), daemon=True).start()
        logger.info("Steam QR sign-in started; waiting for approval in the Steam app")
        interval = float(begin.get("interval") or 5)
        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            status = await _post("IAuthenticationService/PollAuthSessionStatus", {"client_id": client_id, "request_id": request_id})
            if status.get("new_challenge_url"):
                write_qr_page(status["new_challenge_url"])
            if status.get("refresh_token"):
                steamid = str(jwt_claims(status["refresh_token"]).get("sub", ""))
                session = self._store({
                    "refresh_token": status["refresh_token"], "access_token": status.get("access_token", ""),
                    "steamid": steamid, "account_name": status.get("account_name", ""),
                })
                write_qr_page("", f"Listo, Steam quedó conectado como {session['account_name']}. Ya puedes cerrar esta pestaña.", done=True)
                logger.info("Steam account connected")
                return session
        write_qr_page("", "Se acabó el tiempo para aprobar. Pídele a Autopilot que vuelva a conectar Steam.", done=True)
        raise ToolError("No aprobaste el inicio de sesión de Steam a tiempo. Vuelve a intentarlo.")

    async def _renew(self, session: dict[str, Any]) -> dict[str, Any]:
        """Get a fresh access token from the refresh token."""
        result = await _post("IAuthenticationService/GenerateAccessTokenForApp", {
            "refresh_token": session["refresh_token"], "steamid": session["steamid"],
        })
        if not result.get("access_token"):
            raise ToolError("Steam no renovó el acceso.")
        session["access_token"] = result["access_token"]
        if result.get("refresh_token"):
            session["refresh_token"] = result["refresh_token"]
        logger.info("Steam access token renewed")
        return self._store(session)

    async def access_token(self, allow_login: bool = True, force_renew: bool = False) -> str:
        """Return a valid access token; renews it, and signs in when allowed. '' when unavailable and login not allowed."""
        async with self._lock:
            session = self.stored()
            if not session.get("refresh_token"):
                if not allow_login:
                    return ""
                return (await self.login())["access_token"]
            if not force_renew and session.get("access_expires_at", 0) > time.time() + ACCESS_TOKEN_MARGIN_SECONDS:
                return session["access_token"]
            try:
                return (await self._renew(session))["access_token"]
            except (ToolError, PermissionError) as exc:
                logger.warning("Steam renewal failed (%s); a new sign-in is needed", exc)
                if not allow_login:
                    return ""
                return (await self.login())["access_token"]

    async def call(self, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call an authenticated Steam service method (signs in on first use; renews once on 401)."""
        for attempt in range(2):
            token = await self.access_token(force_renew=attempt > 0)
            try:
                return await _post(path, {**(data or {}), "access_token": token})
            except PermissionError:
                logger.warning("Steam %s returned 401; renewing the token", path)
        raise ToolError("Steam rechazó la sesión; pídele a Autopilot que vuelva a conectar Steam.")


session = SteamSession()
"""Process-wide Steam session used by the Steam MCP server."""
