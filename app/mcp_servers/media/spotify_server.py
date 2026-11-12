"""Spotify MCP server: the user's taste, search, playlists and playback (Web API, OAuth PKCE).

The first call without a token opens the browser to authorize the user's account; the
callback lands on a one-shot listener at `SPOTIFY_REDIRECT_URI`. Tokens are stored
encrypted with DPAPI and refreshed automatically. Creating playlists and adding songs
only touch the user's own account and are reversible (policy: auto); removing items
and unfollowing playlists are destructive (approval).
"""

import asyncio
import base64
import hashlib
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.tuning import tuning
from mcp_servers.shared.common import server_data_dir, setup_server_logging
from mcp_servers.shared.secure_store import load_json, save_json

CLIENT_ID_ENV = "SPOTIFY_CLIENT_ID"
"""Env var with the Spotify app's Client ID (from Key Vault; PKCE needs no client secret)."""

REDIRECT_URI_ENV = "SPOTIFY_REDIRECT_URI"
"""Env var with the OAuth loopback callback registered in the Spotify dashboard (set in the MCP registry)."""

logger = setup_server_logging("spotify")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

OWN_ACCOUNT_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Reversible changes to the user's own account (policy: auto)."""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
"""Removing music or playlists (policy: approval)."""

API = "https://api.spotify.com/v1"
"""Spotify Web API base URL."""

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
"""OAuth authorization endpoint."""

TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105
"""OAuth token endpoint (PKCE: no client secret)."""

DEFAULT_REDIRECT_URI = "http://127.0.0.1:8766/callback"
"""Loopback redirect registered in the Spotify dashboard."""

SCOPES = (
    "user-read-private user-read-email user-top-read user-library-read user-read-recently-played "
    "playlist-read-private playlist-read-collaborative playlist-modify-private playlist-modify-public "
    "user-read-playback-state user-modify-playback-state user-read-currently-playing"
)
"""Permissions requested at login."""

LOGIN_TIMEOUT_SECONDS = tuning("spotify_server", "login_timeout_seconds")
"""How long the server waits for the user to authorize in the browser."""

HTTP_TIMEOUT_SECONDS = tuning("spotify_server", "http_timeout_seconds")
"""Timeout of one Web API call."""

MAX_ITEMS_PER_ADD = 100
"""Spotify's limit of URIs per add-items request."""

server = MCPServer("spotify", instructions="The user's Spotify: taste, search, playlists and playback.")


def token_path() -> Path:
    """Return the encrypted token file in the Autopilot data dir."""
    return server_data_dir() / "spotify_token.bin"


def pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorize_url(client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    """Build the authorization URL for the PKCE flow."""
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri,
        "code_challenge_method": "S256", "code_challenge": challenge, "scope": SCOPES, "state": state,
    })


def _wait_for_code(redirect_uri: str, expected_state: str, timeout: int) -> str:
    """Serve one request on the loopback redirect and return the authorization code."""
    parsed = urlparse(redirect_uri)
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        """One-shot OAuth callback handler."""

        def do_GET(self) -> None:  # noqa: N802 - http.server API name
            """Capture code/state and show a friendly page."""
            query = parse_qs(urlparse(self.path).query)
            result.update({key: values[0] for key, values in query.items()})
            ok = "code" in result and result.get("state") == expected_state
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            message = (
                "Listo, Spotify quedó conectado a Ignite Autopilot. Ya puedes cerrar esta pestaña."
                if ok else "No se pudo conectar Spotify. Vuelve a intentarlo desde Autopilot."
            )
            self.wfile.write(f"<html><body style='font-family:Segoe UI;padding:40px'><h2>{message}</h2></body></html>".encode())

        def log_message(self, fmt: str, *args: Any) -> None:
            """Route http.server access logs to our logger."""
            logger.info("callback: " + fmt, *args)

    httpd = HTTPServer((parsed.hostname or "127.0.0.1", parsed.port or 80), Handler)
    httpd.timeout = timeout
    try:
        httpd.handle_request()
    finally:
        httpd.server_close()
    if result.get("error"):
        raise ToolError(f"Spotify rechazó la autorización: {result['error']}")
    if result.get("state") != expected_state or "code" not in result:
        raise ToolError("No llegó la autorización de Spotify a tiempo. Vuelve a intentarlo.")
    return result["code"]


class SpotifyAuth:
    """Holds and refreshes the user's tokens."""

    def __init__(self) -> None:
        """Read configuration from the environment."""
        self.client_id = os.getenv(CLIENT_ID_ENV, "").strip()
        self.redirect_uri = os.getenv(REDIRECT_URI_ENV, DEFAULT_REDIRECT_URI)
        self._lock = asyncio.Lock()

    def _require_client(self) -> None:
        """Fail with a user-safe message when the Client ID is missing."""
        if not self.client_id:
            raise ToolError("Spotify no está configurado: falta SPOTIFY-CLIENT-ID en el Key Vault de Autopilot.")

    async def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        """POST to the token endpoint and return the JSON (raises ToolError)."""
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        if response.status_code != 200:
            logger.error("Spotify token endpoint %s: %s", response.status_code, response.text[:200])
            raise ToolError(f"Spotify no entregó el token ({response.status_code}). Revisa el Client ID y el Redirect URI {self.redirect_uri}.")
        return response.json()

    def _store(self, payload: dict[str, Any], previous_refresh: str = "") -> dict[str, Any]:
        """Persist tokens (encrypted) with an absolute expiry."""
        token = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token") or previous_refresh,
            "expires_at": time.time() + int(payload.get("expires_in", 3600)) - 60,
        }
        save_json(token_path(), token)
        return token

    async def probe_client(self) -> None:
        """Ask the token endpoint about the Client ID before opening the browser (raises ToolError if invalid).

        A dummy authorization code returns `invalid_grant` for a real app and `invalid_client`
        for an unknown Client ID, so the user is not left waiting on a dead login page.
        """
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = await client.post(TOKEN_URL, data={
                    "grant_type": "authorization_code", "code": "autopilot-probe", "redirect_uri": self.redirect_uri,
                    "client_id": self.client_id, "code_verifier": "x" * 43,
                })
            error = response.json().get("error", "") if response.content else ""
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Spotify client probe skipped: %s", exc)
            return
        if error == "invalid_client":
            logger.error("Spotify rejected the configured Client ID")
            raise ToolError(
                "Spotify dice que el Client ID no es válido. Copia el 'Client ID' de tu app en developer.spotify.com/dashboard "
                "(Settings → Basic Information) y guárdalo como SPOTIFY-CLIENT-ID en el Key Vault de Autopilot."
            )

    async def login(self) -> dict[str, Any]:
        """Run the browser PKCE flow and store the tokens."""
        self._require_client()
        await self.probe_client()
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(16)
        url = authorize_url(self.client_id, self.redirect_uri, challenge, state)
        logger.info("Opening the browser for Spotify authorization")
        waiter = asyncio.get_running_loop().run_in_executor(None, _wait_for_code, self.redirect_uri, state, LOGIN_TIMEOUT_SECONDS)
        Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        code = await waiter
        payload = await self._token_request({
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "client_id": self.client_id, "code_verifier": verifier,
        })
        logger.info("Spotify account connected")
        return self._store(payload)

    async def access_token(self) -> str:
        """Return a valid access token, refreshing or logging in when needed."""
        async with self._lock:
            token = load_json(token_path())
            if token and token.get("expires_at", 0) > time.time():
                return token["access_token"]
            self._require_client()
            if token and token.get("refresh_token"):
                try:
                    payload = await self._token_request({"grant_type": "refresh_token", "refresh_token": token["refresh_token"], "client_id": self.client_id})
                    return self._store(payload, token["refresh_token"])["access_token"]
                except ToolError:
                    logger.warning("Spotify refresh failed; asking the user to log in again")
            return (await self.login())["access_token"]


auth = SpotifyAuth()


async def api(method: str, path: str, *, params: dict | None = None, json: Any = None, fallback: str | None = None) -> Any:
    """Call the Web API; retries once on 401 and once on `fallback` path when the endpoint is 404."""
    for attempt in range(2):
        token = await auth.access_token()
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.request(method, API + path, params=params, json=json, headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 401 and attempt == 0:
            save_json(token_path(), {**(load_json(token_path()) or {}), "expires_at": 0})
            continue
        if response.status_code == 404 and fallback:
            path, fallback = fallback, None
            continue
        if response.status_code == 204 or not response.content:
            return {}
        if response.status_code >= 400:
            detail = response.json().get("error", {}).get("message", response.text[:200]) if response.content else ""
            logger.error("Spotify %s %s -> %s %s", method, path, response.status_code, detail)
            if response.status_code == 403 and "premium" in str(detail).lower():
                raise ToolError("Esa acción requiere Spotify Premium.")
            raise ToolError(f"Spotify respondió {response.status_code}: {detail}")
        return response.json()
    raise ToolError("Spotify rechazó el acceso; vuelve a conectar la cuenta.")


def _track_line(track: dict[str, Any]) -> str:
    """Format a track as 'Artist — Title (uri)'."""
    artists = ", ".join(a.get("name", "") for a in track.get("artists", []))
    return f"{artists} — {track.get('name', '')} ({track.get('uri', '')})"


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def connect_account() -> str:
    """Connect (or reconnect) the user's Spotify account through the browser."""
    token = await auth.login()
    profile = await api("GET", "/me")
    until = time.strftime("%H:%M", time.localtime(token["expires_at"]))
    return f"Spotify conectado como {profile.get('display_name') or profile.get('id')} ({profile.get('product', '')}). Token válido hasta {until}."


@server.tool(annotations=READ)
async def my_profile() -> str:
    """Return the connected Spotify profile (name, country, plan)."""
    profile = await api("GET", "/me")
    return f"{profile.get('display_name')} · {profile.get('country')} · plan {profile.get('product')} · id {profile.get('id')}"


@server.tool(annotations=READ)
async def top_items(kind: str = "tracks", time_range: str = "medium_term", limit: int = 20) -> str:
    """Return the user's top `tracks` or `artists` for short_term (4 weeks), medium_term (6 months) or long_term."""
    kind = "artists" if kind.startswith("artist") else "tracks"
    data = await api("GET", f"/me/top/{kind}", params={"time_range": time_range, "limit": max(1, min(limit, 50))})
    items = data.get("items", [])
    if kind == "artists":
        return "\n".join(f"{a['name']} · géneros: {', '.join(a.get('genres', [])[:3]) or '—'} ({a['uri']})" for a in items) or "Sin datos."
    return "\n".join(_track_line(t) for t in items) or "Sin datos."


@server.tool(annotations=READ)
async def recently_played(limit: int = 20) -> str:
    """Return the most recently played tracks."""
    data = await api("GET", "/me/player/recently-played", params={"limit": max(1, min(limit, 50))})
    return "\n".join(_track_line(item["track"]) for item in data.get("items", [])) or "Sin historial reciente."


@server.tool(annotations=READ)
async def search(query: str, kind: str = "track", limit: int = 10) -> str:
    """Search the catalog; kind is track, artist, album or playlist. Use 'artist:Name track:Title' filters for precision."""
    kind = kind if kind in ("track", "artist", "album", "playlist") else "track"
    data = await api("GET", "/search", params={"q": query, "type": kind, "limit": max(1, min(limit, 50))})
    items = (data.get(f"{kind}s") or {}).get("items", [])
    items = [item for item in items if item]
    if kind == "track":
        return "\n".join(_track_line(t) for t in items) or "Sin resultados."
    return "\n".join(f"{i.get('name')} ({i.get('uri')})" for i in items) or "Sin resultados."


@server.tool(annotations=READ)
async def my_playlists(limit: int = 30) -> str:
    """List the user's playlists with id and size."""
    data = await api("GET", "/me/playlists", params={"limit": max(1, min(limit, 50))})
    rows = []
    for p in data.get("items", []):
        if not p:
            continue
        total = (p.get("items") or p.get("tracks") or {}).get("total", "?")
        rows.append(f"{p.get('name')} · {total} canciones · id {p.get('id')}")
    return "\n".join(rows) or "No tienes playlists."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def create_playlist(name: str, description: str = "", public: bool = False, track_uris: list[str] | None = None) -> str:
    """Create a playlist in the user's account and optionally add tracks (spotify:track:... URIs)."""
    body = {"name": name[:100], "description": description[:300], "public": public}
    me = await api("GET", "/me")
    playlist = await api("POST", "/me/playlists", json=body, fallback=f"/users/{me['id']}/playlists")
    added = await _add(playlist["id"], track_uris or [])
    url = playlist.get("external_urls", {}).get("spotify", "")
    logger.info("Playlist %s created with %d tracks", playlist["id"], added)
    return f"Playlist '{playlist.get('name')}' creada con {added} canciones. {url} (id {playlist['id']})"


async def _add(playlist_id: str, uris: list[str]) -> int:
    """Add track URIs in batches; returns how many were sent."""
    clean = [uri for uri in uris if isinstance(uri, str) and uri.startswith("spotify:")]
    for start in range(0, len(clean), MAX_ITEMS_PER_ADD):
        batch = clean[start:start + MAX_ITEMS_PER_ADD]
        await api("POST", f"/playlists/{playlist_id}/items", json={"uris": batch}, fallback=f"/playlists/{playlist_id}/tracks")
    return len(clean)


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def add_to_playlist(playlist_id: str, track_uris: list[str]) -> str:
    """Add tracks (spotify:track:... URIs) to one of the user's playlists."""
    added = await _add(playlist_id, track_uris)
    return f"Agregadas {added} canciones a la playlist {playlist_id}."


@server.tool(annotations=DESTRUCTIVE)
async def remove_from_playlist(playlist_id: str, track_uris: list[str]) -> str:
    """Remove tracks from one of the user's playlists."""
    body = {"items": [{"uri": uri} for uri in track_uris], "tracks": [{"uri": uri} for uri in track_uris]}
    await api("DELETE", f"/playlists/{playlist_id}/items", json=body, fallback=f"/playlists/{playlist_id}/tracks")
    return f"Quitadas {len(track_uris)} canciones de la playlist {playlist_id}."


@server.tool(annotations=READ)
async def now_playing() -> str:
    """Return what is playing now and on which device."""
    data = await api("GET", "/me/player")
    if not data or not data.get("item"):
        return "No hay nada sonando ahora."
    device = data.get("device", {}).get("name", "?")
    return f"{'▶' if data.get('is_playing') else '⏸'} {_track_line(data['item'])} en {device}"


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def play(context_uri: str = "", track_uris: list[str] | None = None) -> str:
    """Start or resume playback: a playlist/album (context_uri), specific tracks, or resume when both are empty (Premium)."""
    body: dict[str, Any] = {}
    if context_uri:
        body["context_uri"] = context_uri
    elif track_uris:
        body["uris"] = track_uris[:100]
    await api("PUT", "/me/player/play", json=body or None)
    return "Reproduciendo."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def pause() -> str:
    """Pause playback (Premium)."""
    await api("PUT", "/me/player/pause")
    return "Pausado."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def next_track() -> str:
    """Skip to the next track (Premium)."""
    await api("POST", "/me/player/next")
    return "Siguiente canción."


if __name__ == "__main__":
    server.run()
