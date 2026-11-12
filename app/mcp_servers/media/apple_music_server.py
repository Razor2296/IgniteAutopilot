"""Apple Music MCP server: search, library playlists and playback handoff (MusicKit API).

Needs an Apple Developer MusicKit key (Team ID, Key ID, private `.p8`). The first call
without a Music User Token opens a local MusicKit-on-the-Web page; the user signs in
with Apple Music and the token is stored encrypted with DPAPI. Creating playlists and
adding songs only touch the user's library (policy: auto); removing items is destructive.
Playback on Windows opens the track or playlist in the Apple Music app (no remote
player API like Spotify's).
"""

import asyncio
import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.module_config import module_value
from mcp_servers.shared.common import server_data_dir, setup_server_logging
from mcp_servers.shared.secure_store import load_json, save_json

TEAM_ID_ENV = "APPLE_MUSIC_TEAM_ID"
"""Env var with the Apple Developer Team ID (secret, from Key Vault)."""

KEY_ID_ENV = "APPLE_MUSIC_KEY_ID"
"""Env var with the MusicKit key id (secret, from Key Vault)."""

PRIVATE_KEY_ENV = "APPLE_MUSIC_PRIVATE_KEY"
"""Env var with the MusicKit .p8 private key (secret, from Key Vault)."""

REDIRECT_URI_ENV = "APPLE_MUSIC_REDIRECT_URI"
"""Env var with the loopback URL that captures the Music User Token (set in the MCP registry)."""

logger = setup_server_logging("apple_music")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

OWN_ACCOUNT_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Reversible changes to the user's own library (policy: auto)."""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
"""Removing music or playlists (policy: approval)."""

API = module_value("apple_music_server", "api")
"""Apple Music API base URL."""

DEFAULT_REDIRECT_URI = module_value("apple_music_server", "default_redirect_uri")
"""Loopback listener that serves MusicKit JS and captures the Music User Token."""

DEFAULT_STOREFRONT = module_value("apple_music_server", "default_storefront")
"""Catalog storefront when the account has not been resolved yet."""

TOKEN_TTL_SECONDS = module_value("apple_music_server", "token_ttl_seconds")
"""Developer JWT lifetime (Apple allows up to six months; we rotate often)."""

LOGIN_TIMEOUT_SECONDS = module_value("apple_music_server", "login_timeout_seconds")
"""How long the server waits for the user to authorize in the browser."""

HTTP_TIMEOUT_SECONDS = module_value("apple_music_server", "http_timeout_seconds")
"""Timeout of one Apple Music API call."""

MAX_TRACKS_PER_ADD = 100
"""Batch size when adding songs to a library playlist."""

server = MCPServer("apple_music", instructions="The user's Apple Music: search, library playlists and playback.")


def token_path() -> Path:
    """Return the encrypted token file in the Autopilot data dir."""
    return server_data_dir() / "apple_music_token.bin"


def normalize_private_key(raw: str) -> str:
    """Turn a Key Vault / env private key into a PEM string (handles literal \\n)."""
    text = raw.strip().replace("\\n", "\n")
    if "BEGIN PRIVATE KEY" not in text and text:
        text = "-----BEGIN PRIVATE KEY-----\n" + text + "\n-----END PRIVATE KEY-----"
    return text


def developer_token(team_id: str, key_id: str, private_key: str, now: int | None = None) -> str:
    """Sign a MusicKit developer JWT (ES256) valid for TOKEN_TTL_SECONDS."""
    issued = int(time.time() if now is None else now)
    return jwt.encode(
        {"iss": team_id, "iat": issued, "exp": issued + TOKEN_TTL_SECONDS},
        normalize_private_key(private_key),
        algorithm="ES256",
        headers={"alg": "ES256", "kid": key_id},
    )


def _auth_page(dev_token: str, state: str) -> bytes:
    """HTML that loads MusicKit on the Web, authorizes, and posts the user token back."""
    payload = json.dumps({"developerToken": dev_token, "state": state})
    html = f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>Ignite Autopilot · Apple Music</title>
<style>body{{font-family:Segoe UI,sans-serif;padding:40px;max-width:520px}}button{{padding:10px 18px;font-size:16px}}</style>
</head><body>
<h2>Conectar Apple Music</h2>
<p>Autoriza Ignite Autopilot para leer y editar tu biblioteca (listas). Luego puedes cerrar esta pestaña.</p>
<p id="status">Cargando MusicKit…</p>
<button id="go" hidden>Autorizar Apple Music</button>
<script src="https://js-cdn.music.apple.com/musickit/v3/musickit.js" data-web-components></script>
<script>
const cfg = {payload};
const status = document.getElementById('status');
const go = document.getElementById('go');
async function boot() {{
  try {{
    await MusicKit.configure({{ developerToken: cfg.developerToken, app: {{ name: 'Ignite Autopilot', build: '0.1.0' }} }});
    const music = MusicKit.getInstance();
    go.hidden = false;
    status.textContent = 'Pulsa el botón e inicia sesión con tu Apple ID (suscripción Apple Music).';
    go.onclick = async () => {{
      try {{
        status.textContent = 'Esperando autorización…';
        await music.authorize();
        const token = music.musicUserToken;
        if (!token) throw new Error('MusicKit no devolvió Music User Token');
        const body = new URLSearchParams({{ music_user_token: token, state: cfg.state }});
        const res = await fetch('/callback', {{ method: 'POST', headers: {{ 'Content-Type': 'application/x-www-form-urlencoded' }}, body }});
        status.textContent = res.ok
          ? 'Listo, Apple Music quedó conectado a Ignite Autopilot. Ya puedes cerrar esta pestaña.'
          : 'No se pudo guardar el token. Vuelve a intentarlo desde Autopilot.';
        go.hidden = true;
      }} catch (err) {{
        status.textContent = 'Error: ' + (err && err.message ? err.message : err);
      }}
    }};
  }} catch (err) {{
    status.textContent = 'No se pudo iniciar MusicKit: ' + (err && err.message ? err.message : err);
  }}
}}
if (window.MusicKit) boot();
else document.addEventListener('musickitloaded', boot);
</script></body></html>"""
    return html.encode("utf-8")


def _wait_for_user_token(redirect_uri: str, expected_state: str, dev_token: str, timeout: int) -> str:
    """Serve the MusicKit page and return the Music User Token posted by the browser."""
    parsed = urlparse(redirect_uri)
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        """Serves the auth page on GET and captures the token on POST /callback."""

        def do_GET(self) -> None:  # noqa: N802 - http.server API name
            """Serve the MusicKit authorization page (any path on this listener)."""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(_auth_page(dev_token, expected_state))

        def do_POST(self) -> None:  # noqa: N802 - http.server API name
            """Capture music_user_token + state from the MusicKit page."""
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            form = parse_qs(raw)
            result.update({key: values[0] for key, values in form.items()})
            ok = bool(result.get("music_user_token")) and result.get("state") == expected_state
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ok" if ok else b"error")

        def log_message(self, fmt: str, *args: Any) -> None:
            """Route http.server access logs to our logger."""
            logger.info("callback: " + fmt, *args)

    httpd = HTTPServer((parsed.hostname or "127.0.0.1", parsed.port or 80), Handler)
    httpd.timeout = timeout
    try:
        # First request: browser loads the page. Second: MusicKit posts the token.
        deadline = time.time() + timeout
        while "music_user_token" not in result and time.time() < deadline:
            httpd.handle_request()
    finally:
        httpd.server_close()
    if result.get("state") != expected_state or not result.get("music_user_token"):
        raise ToolError("No llegó la autorización de Apple Music a tiempo. Vuelve a intentarlo.")
    return result["music_user_token"]


class AppleMusicAuth:
    """Holds the MusicKit developer JWT and the user's Music User Token."""

    def __init__(self) -> None:
        """Read MusicKit credentials from the environment."""
        self.team_id = os.getenv(TEAM_ID_ENV, "").strip()
        self.key_id = os.getenv(KEY_ID_ENV, "").strip()
        self.private_key = os.getenv(PRIVATE_KEY_ENV, "").strip()
        self.redirect_uri = os.getenv(REDIRECT_URI_ENV, DEFAULT_REDIRECT_URI)
        self._lock = asyncio.Lock()
        self._dev_token = ""
        self._dev_expires_at = 0.0

    def _require_keys(self) -> None:
        """Fail with a user-safe message when MusicKit credentials are missing."""
        missing = [name for name, value in (
            ("APPLE-MUSIC-TEAM-ID", self.team_id),
            ("APPLE-MUSIC-KEY-ID", self.key_id),
            ("APPLE-MUSIC-PRIVATE-KEY", self.private_key),
        ) if not value]
        if missing:
            raise ToolError(
                "Apple Music no está configurado: falta "
                + ", ".join(missing)
                + " en el Key Vault de Autopilot (MusicKit en developer.apple.com)."
            )

    def mint_developer_token(self) -> str:
        """Return a cached or freshly signed developer JWT."""
        self._require_keys()
        if self._dev_token and self._dev_expires_at > time.time() + 60:
            return self._dev_token
        try:
            token = developer_token(self.team_id, self.key_id, self.private_key)
        except Exception as exc:
            logger.error("Apple Music developer JWT failed: %s", exc)
            raise ToolError(
                "No se pudo firmar el token de Apple Music. Revisa Team ID, Key ID y la clave .p8 (APPLE-MUSIC-PRIVATE-KEY)."
            ) from exc
        self._dev_token = token
        self._dev_expires_at = time.time() + TOKEN_TTL_SECONDS - 60
        return token

    async def login(self) -> dict[str, Any]:
        """Open MusicKit on the Web and store the Music User Token."""
        dev = self.mint_developer_token()
        state = secrets.token_urlsafe(16)
        logger.info("Opening the browser for Apple Music authorization")
        waiter = asyncio.get_running_loop().run_in_executor(
            None, _wait_for_user_token, self.redirect_uri, state, dev, LOGIN_TIMEOUT_SECONDS,
        )
        Thread(target=webbrowser.open, args=(self.redirect_uri,), daemon=True).start()
        user_token = await waiter
        payload = {"music_user_token": user_token, "storefront": DEFAULT_STOREFRONT}
        save_json(token_path(), payload)
        logger.info("Apple Music account connected")
        return payload

    async def credentials(self) -> tuple[str, str, str]:
        """Return (developer_token, music_user_token, storefront), logging in when needed."""
        async with self._lock:
            stored = load_json(token_path()) or {}
            if not stored.get("music_user_token"):
                stored = await self.login()
            return self.mint_developer_token(), stored["music_user_token"], stored.get("storefront") or DEFAULT_STOREFRONT

    def set_storefront(self, storefront: str) -> None:
        """Persist the resolved storefront next to the user token."""
        stored = load_json(token_path()) or {}
        stored["storefront"] = storefront
        if stored.get("music_user_token"):
            save_json(token_path(), stored)


auth = AppleMusicAuth()


async def api(method: str, path: str, *, params: dict | None = None, json_body: Any = None) -> Any:
    """Call Apple Music API with developer + user tokens; retries once on 401 by re-login."""
    for attempt in range(2):
        dev, user, _storefront = await auth.credentials()
        headers = {"Authorization": f"Bearer {dev}", "Music-User-Token": user}
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.request(method, API + path, params=params, json=json_body, headers=headers)
        if response.status_code == 401 and attempt == 0:
            logger.warning("Apple Music 401; clearing user token and asking to log in again")
            save_json(token_path(), {})
            await auth.login()
            continue
        if response.status_code == 204 or not response.content:
            return {}
        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                detail = body.get("errors", [{}])[0].get("detail") or body.get("errors", [{}])[0].get("title") or response.text[:200]
            except ValueError:
                logger.debug("Apple Music error body is not JSON")
                detail = response.text[:200]
            logger.error("Apple Music %s %s -> %s %s", method, path, response.status_code, detail)
            raise ToolError(f"Apple Music respondió {response.status_code}: {detail}")
        return response.json()
    raise ToolError("Apple Music rechazó el acceso; vuelve a conectar la cuenta.")


async def resolve_storefront() -> str:
    """Return the user's storefront from /me/storefront (cached on disk)."""
    stored = load_json(token_path()) or {}
    if stored.get("storefront") and stored["storefront"] != DEFAULT_STOREFRONT:
        return stored["storefront"]
    data = await api("GET", "/me/storefront")
    code = (data.get("data") or [{}])[0].get("id") or DEFAULT_STOREFRONT
    auth.set_storefront(code)
    return code


def _song_line(item: dict[str, Any]) -> str:
    """Format a catalog or library song as 'Artist — Title (id)'."""
    attributes = item.get("attributes") or {}
    artist = attributes.get("artistName") or "?"
    title = attributes.get("name") or "?"
    return f"{artist} — {title} ({item.get('id', '')})"


def _open_url(url: str) -> str:
    """Open a music.apple.com URL so the Apple Music app (or browser) handles playback."""
    try:
        os.startfile(url)  # noqa: S606 - user-requested launch, risk handled by policy
    except OSError as exc:
        logger.warning("No app for %s (%s); using the browser", url, exc)
        try:
            webbrowser.open(url)
        except webbrowser.Error as browser_exc:
            logger.error("Browser could not open %s: %s", url, browser_exc)
            raise ToolError(f"No pude abrir {url}: {browser_exc}") from browser_exc
    return url


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def connect_account() -> str:
    """Connect (or reconnect) the user's Apple Music account through MusicKit in the browser."""
    await auth.login()
    storefront = await resolve_storefront()
    return f"Apple Music conectado. Storefront {storefront}."


@server.tool(annotations=READ)
async def my_profile() -> str:
    """Return the connected storefront and whether the library is reachable."""
    storefront = await resolve_storefront()
    playlists = await api("GET", "/me/library/playlists", params={"limit": 1})
    total = playlists.get("meta", {}).get("total")
    hint = f"{total} playlists en la biblioteca" if total is not None else "biblioteca accesible"
    return f"Apple Music · storefront {storefront} · {hint}"


@server.tool(annotations=READ)
async def search(query: str, kind: str = "songs", limit: int = 10) -> str:
    """Search the Apple Music catalog. kind: songs, artists, albums or playlists."""
    allowed = {"songs", "artists", "albums", "playlists"}
    kind = kind if kind in allowed else "songs"
    storefront = await resolve_storefront()
    data = await api(
        "GET",
        f"/catalog/{storefront}/search",
        params={"term": query, "types": kind, "limit": max(1, min(limit, 25))},
    )
    items = ((data.get("results") or {}).get(kind) or {}).get("data") or []
    if kind == "songs":
        return "\n".join(_song_line(item) for item in items) or "Sin resultados."
    rows = []
    for item in items:
        name = (item.get("attributes") or {}).get("name", "?")
        rows.append(f"{name} ({item.get('id')})")
    return "\n".join(rows) or "Sin resultados."


@server.tool(annotations=READ)
async def my_playlists(limit: int = 30) -> str:
    """List the user's library playlists with id and size when available."""
    data = await api("GET", "/me/library/playlists", params={"limit": max(1, min(limit, 100))})
    rows = []
    for item in data.get("data") or []:
        attributes = item.get("attributes") or {}
        track_count = attributes.get("trackCount", "?")
        rows.append(f"{attributes.get('name', '?')} · {track_count} canciones · id {item.get('id')}")
    return "\n".join(rows) or "No tienes playlists en la biblioteca."


@server.tool(annotations=READ)
async def recently_played(limit: int = 20) -> str:
    """Return recently played catalog tracks (Apple Music subscription)."""
    data = await api("GET", "/me/recent/played/tracks", params={"limit": max(1, min(limit, 30))})
    items = data.get("data") or []
    return "\n".join(_song_line(item) for item in items) or "Sin historial reciente."


@server.tool(annotations=READ)
async def heavy_rotation(limit: int = 10) -> str:
    """Return albums/playlists in the user's heavy rotation."""
    data = await api("GET", "/me/history/heavy-rotation", params={"limit": max(1, min(limit, 30))})
    rows = []
    for item in data.get("data") or []:
        attributes = item.get("attributes") or {}
        rows.append(f"{attributes.get('name', '?')} · {item.get('type')} ({item.get('id')})")
    return "\n".join(rows) or "Sin heavy rotation."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def create_playlist(name: str, description: str = "", track_ids: list[str] | None = None) -> str:
    """Create a library playlist and optionally add catalog song ids."""
    attributes: dict[str, Any] = {"name": name[:100]}
    if description:
        attributes["description"] = description[:300]
    body: dict[str, Any] = {"attributes": attributes}
    tracks = [tid for tid in (track_ids or []) if isinstance(tid, str) and tid]
    if tracks:
        body["relationships"] = {
            "tracks": {"data": [{"id": tid, "type": "songs"} for tid in tracks[:MAX_TRACKS_PER_ADD]]},
        }
    created = await api("POST", "/me/library/playlists", json_body=body)
    item = (created.get("data") or [{}])[0]
    playlist_id = item.get("id", "?")
    logger.info("Apple Music playlist %s created with %d tracks", playlist_id, len(tracks))
    return f"Playlist '{name}' creada con {len(tracks)} canciones (id {playlist_id})."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def add_to_playlist(playlist_id: str, track_ids: list[str]) -> str:
    """Add catalog song ids to one of the user's library playlists."""
    clean = [tid for tid in track_ids if isinstance(tid, str) and tid]
    added = 0
    for start in range(0, len(clean), MAX_TRACKS_PER_ADD):
        batch = clean[start:start + MAX_TRACKS_PER_ADD]
        body = {"data": [{"id": tid, "type": "songs"} for tid in batch]}
        await api("POST", f"/me/library/playlists/{playlist_id}/tracks", json_body=body)
        added += len(batch)
    return f"Agregadas {added} canciones a la playlist {playlist_id}."


@server.tool(annotations=DESTRUCTIVE)
async def remove_from_playlist(playlist_id: str, track_ids: list[str]) -> str:
    """Remove tracks from a library playlist by library track ids (approval required)."""
    clean = [tid for tid in track_ids if isinstance(tid, str) and tid]
    for track_id in clean:
        await api("DELETE", f"/me/library/playlists/{playlist_id}/tracks/{track_id}")
    return f"Quitadas {len(clean)} canciones de la playlist {playlist_id}."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def play(song_id: str = "", playlist_id: str = "", album_id: str = "") -> str:
    """Open a catalog song, album or playlist in the Apple Music app / browser for playback."""
    storefront = await resolve_storefront()
    if song_id:
        url = f"https://music.apple.com/{storefront}/song/{song_id}"
    elif album_id:
        url = f"https://music.apple.com/{storefront}/album/{album_id}"
    elif playlist_id:
        # Library playlists use pl.u-… ids; catalog playlists open on the web the same way.
        url = f"https://music.apple.com/{storefront}/playlist/{playlist_id}"
    else:
        raise ToolError("Indica song_id, album_id o playlist_id para reproducir.")
    opened = _open_url(url)
    return f"Abriendo en Apple Music: {opened}"


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def open_library() -> str:
    """Open the Apple Music app library on this PC."""
    try:
        os.startfile("shell:AppsFolder\\AppleInc.AppleMusicWin_nzyj5cx40ttqa!App")  # noqa: S606
        return "Apple Music abierto."
    except OSError as exc:
        logger.warning("Apple Music app not available (%s); opening the web library", exc)
        opened = _open_url("https://music.apple.com/library/recently-added")
        return f"No se pudo abrir la app UWP ({exc}); abierto {opened}."


if __name__ == "__main__":
    server.run()
