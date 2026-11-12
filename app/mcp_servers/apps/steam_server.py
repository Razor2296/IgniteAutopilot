"""Steam MCP server: library, store search, recommendations, wishlists, launch and buy handoff.

Uses the public Steam Web API (key from steamcommunity.com/dev/apikey) plus the
unauthenticated store search endpoints. Launching a game uses `steam://run/<appid>`.
Buying cannot be completed through the API: `buy_game` opens the Steam store page
for that app (policy: external / approval) so the user finishes checkout in Steam.

Write actions on the user's account (wishlist add/remove, cart) use a Steam session from the
QR sign-in in `steam_session` (approved in the Steam mobile app; tokens in DPAPI). Autopilot
also tracks the games it adds in `<data>/steam_wishlist.json` (reason, target price) and
`wishlist_deals` reports new discounts on them and on the Steam wishlist (the engine runs it
as a watcher and emails the result). Paying is never automatic: `checkout` / `buy_game`
open the Steam cart for the user to confirm (policy: external / approval).
"""

import json
import os
import re
import subprocess
import time
import winreg
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.module_config import module_value
from mcp_servers.apps import steam_session
from mcp_servers.shared.common import NO_WINDOW, server_data_dir, setup_server_logging

STEAM_KEY_ENV = "STEAM_API_KEY"
"""Env var with the Steam Web API key (secret, from Key Vault)."""

STEAM_ID_ENV = "STEAM_ID"
"""Env var with an explicit SteamID64 (default: the account signed in to the Steam client on this PC)."""

STEAM_CC_ENV = "STEAM_CC"
"""Env var with the store country for prices (set in the MCP registry, e.g. PE)."""

logger = setup_server_logging("steam")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

OWN_ACCOUNT_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Launching Steam or a owned game on this PC (policy: auto)."""

EXTERNAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
"""Opening the store / checkout (money may be spent — policy: approval)."""

API = module_value("steam_server", "api")
"""Public Steam Web API host."""

STORE_API = module_value("steam_server", "store_api")
"""Unauthenticated Steam Store JSON endpoints."""

HTTP_TIMEOUT_SECONDS = module_value("steam_server", "http_timeout_seconds")
"""Timeout of one Steam HTTP call."""

DEFAULT_CC = module_value("steam_server", "default_cc")
"""Store country code when AUTOPILOT / STEAM_CC is unset."""

STEAM_ID64_BASE = 76561197960265728
"""Offset that turns a 32-bit Steam account id into a SteamID64 (individual, public universe)."""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
"""Removing games from Autopilot's wishlist (policy: approval)."""

MAX_DETAIL_LOOKUPS = module_value("steam_server", "max_detail_lookups")
"""Max store-detail calls per tool run (Steam allows ~200 appdetails calls per 5 minutes)."""

MAX_OPEN_PAGES = module_value("steam_server", "max_open_pages")
"""Max store pages opened in one call, so the client is not flooded."""

server = MCPServer("steam", instructions="The user's Steam: library, store search, recommendations, launch and buy.")


def _api_key() -> str:
    """Return the configured Steam Web API key or raise a user-safe ToolError."""
    key = os.getenv(STEAM_KEY_ENV, "").strip()
    if not key:
        raise ToolError(
            "Steam no está configurado: falta STEAM-API-KEY en el Key Vault de Autopilot "
            "(créala en https://steamcommunity.com/dev/apikey)."
        )
    return key


def active_steam_id() -> str:
    """Return the SteamID64 of the account signed in to the local Steam client ('' when none)."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
            account_id, _ = winreg.QueryValueEx(key, "ActiveUser")
    except OSError as exc:
        logger.info("No Steam client session in the registry: %s", exc)
        return ""
    try:
        account_id = int(account_id)
    except (TypeError, ValueError) as exc:
        logger.warning("Unexpected Steam ActiveUser value: %s", exc)
        return ""
    return str(STEAM_ID64_BASE + account_id) if account_id > 0 else ""


def _steam_id() -> str:
    """Return the SteamID64 from STEAM_ID, else from the account signed in to the Steam client."""
    steam_id = os.getenv(STEAM_ID_ENV, "").strip()
    if steam_id.isdigit():
        return steam_id
    if steam_id:
        raise ToolError("STEAM-ID debe ser el SteamID64 numérico; usa resolve_vanity para convertir tu URL personalizada.")
    active = active_steam_id()
    if active:
        return active
    raise ToolError(
        "No sé qué cuenta de Steam usar: abre Steam e inicia sesión, o guarda tu SteamID64 como STEAM-ID en el Key Vault."
    )


def _country() -> str:
    """Return the two-letter store country code."""
    return (os.getenv(STEAM_CC_ENV) or DEFAULT_CC).strip().upper()[:2] or DEFAULT_CC


def steam_exe() -> Path | None:
    """Locate steam.exe from the Windows registry (HKCU then HKLM)."""
    for hive, path, name in (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamExe"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
    ):
        try:
            with winreg.OpenKey(hive, path) as key:
                value, _ = winreg.QueryValueEx(key, name)
        except OSError as exc:
            logger.debug("Steam path not under %s: %s", path, exc)
            continue
        candidate = Path(str(value))
        if candidate.is_dir():
            candidate = candidate / "steam.exe"
        if candidate.is_file():
            return candidate
    return None


async def steam_get(url: str, params: dict[str, Any] | None = None) -> Any:
    """GET JSON from Steam; raise ToolError on HTTP or transport failure."""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        logger.error("Steam request failed: %s", exc)
        raise ToolError(f"No se pudo contactar Steam: {exc}") from exc
    if response.status_code >= 400:
        logger.error("Steam %s -> %s %s", url, response.status_code, response.text[:200])
        raise ToolError(f"Steam respondió {response.status_code}.")
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError as exc:
        raise ToolError("Steam devolvió una respuesta que no es JSON.") from exc


def _open_uri(uri: str) -> str:
    """Open a steam:// or https:// URI with the OS protocol handler."""
    try:
        os.startfile(uri)  # noqa: S606 - user-requested launch, risk handled by policy
    except OSError as exc:
        raise ToolError(f"No se pudo abrir {uri}: {exc}") from exc
    return uri


@server.tool(annotations=READ)
async def connection_status() -> str:
    """Check that the API key, SteamID and local Steam client are configured."""
    key_ok = bool(os.getenv(STEAM_KEY_ENV, "").strip())
    configured = os.getenv(STEAM_ID_ENV, "").strip()
    active = active_steam_id()
    if configured:
        id_line = f"{configured} (STEAM-ID)"
    elif active:
        id_line = f"{active} (sesión activa del cliente Steam)"
    else:
        id_line = "no (abre Steam o guarda STEAM-ID)"
    exe = steam_exe()
    lines = [
        f"API key: {'sí' if key_ok else 'no (STEAM-API-KEY)'}",
        f"SteamID64: {id_line}",
        f"Cliente: {exe if exe else 'no encontrado en el registro'}",
        f"Tienda (cc): {_country()}",
    ]
    return "\n".join(lines)


@server.tool(annotations=READ)
async def my_profile() -> str:
    """Return the public Steam profile for the configured SteamID64."""
    data = await steam_get(
        f"{API}/ISteamUser/GetPlayerSummaries/v2/",
        {"key": _api_key(), "steamids": _steam_id()},
    )
    players = ((data.get("response") or {}).get("players")) or []
    if not players:
        return "No se encontró el perfil (revisa STEAM-ID y la visibilidad del perfil)."
    player = players[0]
    return (
        f"{player.get('personaname')} · id {player.get('steamid')} · "
        f"país {player.get('loccountrycode') or '—'} · "
        f"{player.get('profileurl')}"
    )


@server.tool(annotations=READ)
async def resolve_vanity(vanity_url: str) -> str:
    """Resolve a custom profile URL to a SteamID64 (useful once, then save as STEAM-ID)."""
    data = await steam_get(
        f"{API}/ISteamUser/ResolveVanityURL/v1/",
        {"key": _api_key(), "vanityurl": vanity_url.strip()},
    )
    response = data.get("response") or {}
    if response.get("success") != 1:
        raise ToolError(f"No se pudo resolver el vanity '{vanity_url}'.")
    return f"SteamID64: {response.get('steamid')}"


@server.tool(annotations=READ)
async def owned_games(include_free: bool = True, name_filter: str = "") -> str:
    """List games the user owns (requires a public or friend-visible game library)."""
    data = await steam_get(
        f"{API}/IPlayerService/GetOwnedGames/v1/",
        {
            "key": _api_key(),
            "steamid": _steam_id(),
            "include_appinfo": 1,
            "include_played_free_games": 1 if include_free else 0,
            "format": "json",
        },
    )
    games = ((data.get("response") or {}).get("games")) or []
    needle = name_filter.lower().strip()
    rows = []
    for game in sorted(games, key=lambda item: item.get("playtime_forever", 0), reverse=True):
        name = game.get("name") or f"app {game.get('appid')}"
        if needle and needle not in name.lower():
            continue
        hours = (game.get("playtime_forever") or 0) / 60
        rows.append(f"{name} · {hours:.1f} h · appid {game.get('appid')}")
    header = f"{len(games)} juegos en la biblioteca"
    body = "\n".join(rows[:200]) or "Sin juegos visibles (perfil privado o filtro vacío)."
    return f"{header}\n{body}"


@server.tool(annotations=READ)
async def recently_played(limit: int = 10) -> str:
    """Return games played in the last two weeks."""
    data = await steam_get(
        f"{API}/IPlayerService/GetRecentlyPlayedGames/v1/",
        {"key": _api_key(), "steamid": _steam_id(), "count": max(1, min(limit, 50))},
    )
    games = ((data.get("response") or {}).get("games")) or []
    rows = []
    for game in games:
        weeks = (game.get("playtime_2weeks") or 0) / 60
        total = (game.get("playtime_forever") or 0) / 60
        rows.append(f"{game.get('name')} · {weeks:.1f} h (2 sem) · {total:.1f} h total · appid {game.get('appid')}")
    return "\n".join(rows) or "Sin actividad reciente."


@server.tool(annotations=READ)
async def search_store(query: str, limit: int = 10) -> str:
    """Search the Steam store by name; returns app id, price and platforms."""
    data = await steam_get(
        f"{STORE_API}/storesearch/",
        {"term": query, "l": "english", "cc": _country()},
    )
    items = data.get("items") or []
    rows = []
    for item in items[: max(1, min(limit, 25))]:
        price = item.get("price") or {}
        if price:
            final = price.get("final", 0) / 100
            currency = price.get("currency", "")
            price_txt = f"{final:.2f} {currency}"
        else:
            price_txt = "gratis / sin precio"
        platforms = item.get("platforms") or {}
        plat = ",".join(name for name, ok in (("win", platforms.get("windows")), ("mac", platforms.get("mac")), ("linux", platforms.get("linux"))) if ok)
        rows.append(f"{item.get('name')} · {price_txt} · [{plat or '?'}] · appid {item.get('id')}")
    return "\n".join(rows) or "Sin resultados en la tienda."


@server.tool(annotations=READ)
async def game_details(appid: int) -> str:
    """Return store details for one app (description, genres, price, release)."""
    data = await steam_get(f"{STORE_API}/appdetails", {"appids": appid, "cc": _country(), "l": "english"})
    entry = data.get(str(appid)) or {}
    if not entry.get("success"):
        raise ToolError(f"No hay ficha de tienda para appid {appid}.")
    game = entry.get("data") or {}
    genres = ", ".join(g.get("description", "") for g in game.get("genres") or []) or "—"
    price = (game.get("price_overview") or {}).get("final_formatted") or ("Gratis" if game.get("is_free") else "—")
    short = re.sub(r"<[^>]+>", "", game.get("short_description") or "").strip()
    return (
        f"{game.get('name')} (appid {appid})\n"
        f"Tipo: {game.get('type')} · Lanzamiento: {game.get('release_date', {}).get('date', '—')}\n"
        f"Precio: {price}\n"
        f"Géneros: {genres}\n"
        f"{short}"
    )


@server.tool(annotations=READ)
async def recommend_games(limit: int = 8) -> str:
    """Suggest store titles from genres of the user's most-played owned games (heuristic)."""
    owned = await steam_get(
        f"{API}/IPlayerService/GetOwnedGames/v1/",
        {
            "key": _api_key(),
            "steamid": _steam_id(),
            "include_appinfo": 1,
            "include_played_free_games": 1,
            "format": "json",
        },
    )
    games = ((owned.get("response") or {}).get("games")) or []
    if not games:
        raise ToolError("No hay biblioteca visible para recomendar.")
    top = sorted(games, key=lambda item: item.get("playtime_forever", 0), reverse=True)[:5]
    owned_ids = {int(g["appid"]) for g in games if g.get("appid") is not None}
    genre_hits: dict[str, int] = {}
    seed_names = []
    for game in top:
        seed_names.append(game.get("name") or str(game.get("appid")))
        details = await steam_get(
            f"{STORE_API}/appdetails",
            {"appids": game["appid"], "cc": _country(), "l": "english"},
        )
        entry = (details.get(str(game["appid"])) or {}).get("data") or {}
        for genre in entry.get("genres") or []:
            label = genre.get("description") or ""
            if label:
                genre_hits[label] = genre_hits.get(label, 0) + 1
    if not genre_hits:
        return "No se pudieron leer géneros de tus juegos más jugados."
    top_genre = sorted(genre_hits.items(), key=lambda item: item[1], reverse=True)[0][0]
    search = await steam_get(
        f"{STORE_API}/storesearch/",
        {"term": top_genre, "l": "english", "cc": _country()},
    )
    suggestions = []
    for item in search.get("items") or []:
        appid = item.get("id")
        if appid in owned_ids:
            continue
        price = item.get("price") or {}
        price_txt = f"{(price.get('final') or 0) / 100:.2f} {price.get('currency', '')}" if price else "gratis / sin precio"
        suggestions.append(f"{item.get('name')} · {price_txt} · appid {appid}")
        if len(suggestions) >= max(1, min(limit, 15)):
            break
    header = (
        f"Basado en tus más jugados ({', '.join(seed_names)}) · género dominante: {top_genre}"
    )
    return header + "\n" + ("\n".join(suggestions) or "Sin sugerencias nuevas en la tienda.")


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def launch_game(appid: int) -> str:
    """Launch an installed game through the Steam client (`steam://run/<appid>`)."""
    uri = f"steam://run/{int(appid)}"
    _open_uri(uri)
    logger.info("Launching Steam appid %s", appid)
    return f"Lanzando {uri}"


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def open_steam() -> str:
    """Open the Steam client on this PC."""
    exe = steam_exe()
    if not exe:
        raise ToolError("No encontré steam.exe en el registro de Windows.")
    try:
        subprocess.Popen([str(exe)], close_fds=True, creationflags=NO_WINDOW)
    except OSError as exc:
        raise ToolError(f"No se pudo abrir Steam: {exc}") from exc
    return f"Steam abierto ({exe})."


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def connect_account() -> str:
    """Connect the user's Steam account for wishlist and cart actions (QR approved in the Steam mobile app)."""
    data = await steam_session.session.login()
    return f"Steam conectado como {data.get('account_name') or data.get('steamid')}. Ya puedo editar tu wishlist y tu carrito."


async def purchase_package(appid: int) -> tuple[int | None, str]:
    """Return (packageid of the default purchase option, game name); packageid None when not sold."""
    data = await steam_get(f"{STORE_API}/appdetails", {"appids": appid, "cc": _country(), "l": "spanish"})
    entry = data.get(str(appid)) or {}
    if not entry.get("success"):
        return None, f"app {appid}"
    game = entry.get("data") or {}
    packages = game.get("packages") or []
    return (int(packages[0]) if packages else None), game.get("name") or f"app {appid}"


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def add_to_cart(appids: list[int]) -> str:
    """Add games to the user's real Steam cart (nothing is charged; checkout asks for approval)."""
    added, skipped = [], []
    owned = await _owned_appids()
    for appid in [int(a) for a in appids][:MAX_DETAIL_LOOKUPS]:
        if appid in owned:
            skipped.append(f"appid {appid} (ya lo tienes)")
            continue
        packageid, name = await purchase_package(appid)
        if packageid is None:
            skipped.append(f"{name} (no se vende o es gratis)")
            continue
        await steam_session.session.call("IAccountCartService/AddItemsToCart", {
            "input_json": json.dumps({"user_country": _country(), "items": [{"packageid": packageid}]}),
        })
        added.append(name)
    logger.info("Cart: %d added, %d skipped", len(added), len(skipped))
    text = f"Agregué {len(added)} al carrito de Steam: {', '.join(added) or '—'}."
    if skipped:
        text += " Omitidos: " + ", ".join(skipped) + "."
    return text + " Cuando quieras pagar, dime y abro el checkout (te pido permiso antes)."


@server.tool(annotations=READ)
async def show_cart() -> str:
    """Show the user's Steam cart (requires the Steam account to be connected)."""
    if not steam_session.session.connected():
        return "Steam no está conectado todavía; usa connect_account o pídeme agregar algo al carrito."
    cart = (await steam_session.session.call("IAccountCartService/GetCart", {"user_country": _country()})).get("cart") or {}
    items = cart.get("line_items") or []
    if not items:
        return "Tu carrito de Steam está vacío."
    rows = []
    for item in items:
        price = (item.get("price_when_added") or {}).get("formatted_amount") or ""
        rows.append(f"• paquete {item.get('packageid') or item.get('bundleid')} · {price} · línea {item.get('line_item_id')}")
    subtotal = (cart.get("subtotal") or {}).get("formatted_amount", "")
    return f"Carrito de Steam ({len(items)}):\n" + "\n".join(rows) + (f"\nSubtotal: {subtotal}" if subtotal else "")


@server.tool(annotations=EXTERNAL)
async def checkout() -> str:
    """Open the Steam cart checkout in the client so the user pays (Autopilot never pays)."""
    _open_uri("steam://openurl/https://store.steampowered.com/cart/")
    return "Abrí tu carrito de Steam. Revisa y confirma el pago tú mismo en Steam."


@server.tool(annotations=EXTERNAL)
async def buy_game(appid: int) -> str:
    """Put a game in the Steam cart and open checkout so the user pays (approval: money)."""
    added = await add_to_cart([int(appid)])
    await checkout()
    return added.split(" Cuando quieras pagar")[0] + " Abrí el checkout en Steam para que confirmes el pago."


@server.tool(annotations=EXTERNAL)
async def open_store_page(appid: int) -> str:
    """Open a game's Steam store page in the client or browser."""
    appid = int(appid)
    try:
        _open_uri(f"steam://store/{appid}")
    except ToolError as exc:
        logger.warning("Steam client could not open the store (%s); using the browser", exc)
        _open_uri(f"https://store.steampowered.com/app/{appid}/?cc={quote(_country())}")
    return f"Abrí la ficha de appid {appid} en Steam."


def wishlist_path() -> Path:
    """Return Autopilot's Steam wishlist file in the data dir."""
    return server_data_dir() / "steam_wishlist.json"


def load_wishlist() -> dict[str, dict[str, Any]]:
    """Return Autopilot's wishlist as {appid: item} (empty when missing or unreadable)."""
    path = wishlist_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Wishlist unreadable, starting empty: %s", exc)
        return {}
    return data.get("items", {}) if isinstance(data, dict) else {}


def save_wishlist(items: dict[str, dict[str, Any]]) -> None:
    """Persist Autopilot's wishlist."""
    path = wishlist_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.error("Cannot save wishlist: %s", exc)
        raise ToolError(f"No se pudo guardar la wishlist: {exc}") from exc


async def app_info(appid: int) -> dict[str, Any]:
    """Return name and current price of one app: {name, is_free, final, initial, discount, currency, formatted}."""
    data = await steam_get(f"{STORE_API}/appdetails", {"appids": appid, "cc": _country(), "l": "spanish", "filters": "basic,price_overview"})
    entry = data.get(str(appid)) or {}
    if not entry.get("success"):
        return {"name": f"app {appid}", "missing": True}
    game = entry.get("data") or {}
    price = game.get("price_overview") or {}
    return {
        "name": game.get("name") or f"app {appid}",
        "is_free": bool(game.get("is_free")),
        "final": price.get("final"),
        "initial": price.get("initial"),
        "discount": price.get("discount_percent", 0),
        "currency": price.get("currency", ""),
        "formatted": price.get("final_formatted") or ("Gratis" if game.get("is_free") else "sin precio"),
    }


def price_line(info: dict[str, Any]) -> str:
    """Format the price part of a wishlist row ('19.99 USD (-50%)')."""
    text = info.get("formatted") or "sin precio"
    return f"{text} (-{info['discount']}%)" if info.get("discount") else text


def is_deal(item: dict[str, Any], info: dict[str, Any]) -> bool:
    """True when the game is discounted or at/below the user's target price."""
    if info.get("final") is None:
        return False
    target = item.get("target_price")
    at_target = target is not None and info["final"] <= round(float(target) * 100)
    return bool(info.get("discount")) or at_target


async def _owned_appids() -> set[int]:
    """Return the app ids the user owns (empty set when the library is not readable)."""
    try:
        data = await steam_get(
            f"{API}/IPlayerService/GetOwnedGames/v1/",
            {"key": _api_key(), "steamid": _steam_id(), "include_played_free_games": 1, "format": "json"},
        )
    except ToolError as exc:
        logger.warning("Owned games unavailable for the wishlist check: %s", exc)
        return set()
    return {int(g["appid"]) for g in ((data.get("response") or {}).get("games") or []) if g.get("appid") is not None}


async def steam_wishlist_appids() -> list[dict[str, Any]]:
    """Return the real Steam wishlist items (uses the session token when connected, so private lists work)."""
    params: dict[str, Any] = {"steamid": _steam_id()}
    token = await steam_session.session.access_token(allow_login=False)
    if token:
        params["access_token"] = token
    data = await steam_get(f"{API}/IWishlistService/GetWishlist/v1/", params)
    return sorted((data.get("response") or {}).get("items") or [], key=lambda item: item.get("priority", 0))


@server.tool(annotations=READ)
async def my_wishlist(limit: int = 20) -> str:
    """Read the user's real Steam wishlist (names and current prices for the first `limit` games)."""
    items = await steam_wishlist_appids()
    if not items:
        return "Tu wishlist de Steam está vacía (o es privada y Steam no está conectado)."
    rows = []
    for item in items[: max(1, min(limit, MAX_DETAIL_LOOKUPS))]:
        info = await app_info(int(item["appid"]))
        rows.append(f"{info['name']} · {price_line(info)} · appid {item['appid']}")
    more = f"\n… y {len(items) - len(rows)} más." if len(items) > len(rows) else ""
    return f"{len(items)} juegos en tu wishlist de Steam:\n" + "\n".join(rows) + more


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def wishlist_add(appids: list[int], reason: str = "", target_price: float | None = None) -> str:
    """Add games to the user's real Steam wishlist (skips owned games) and track them for price alerts.

    The first use opens the Steam QR sign-in. `reason` is kept for the user; `target_price` is in the
    store currency (soles for PE) and triggers an alert when the price reaches it.
    """
    items = load_wishlist()
    owned = await _owned_appids()
    added, skipped = [], []
    for appid in [int(a) for a in appids][:MAX_DETAIL_LOOKUPS]:
        if appid in owned:
            skipped.append(f"appid {appid} (ya lo tienes)")
            continue
        info = await app_info(appid)
        if info.get("missing"):
            skipped.append(f"appid {appid} (no existe en la tienda)")
            continue
        await steam_session.session.call("IWishlistService/AddToWishlist", {"appid": appid})
        previous = items.get(str(appid)) or {}
        items[str(appid)] = {
            "appid": appid, "name": info["name"], "reason": reason[:300] or previous.get("reason", ""),
            "target_price": target_price if target_price is not None else previous.get("target_price"),
            "added_at": previous.get("added_at") or time.strftime("%Y-%m-%d"),
            "price_when_added": previous.get("price_when_added") or info.get("formatted"),
            "last_alert_price": previous.get("last_alert_price"),
        }
        added.append(f"{info['name']} · {price_line(info)}")
    save_wishlist(items)
    logger.info("Wishlist: %d added, %d skipped", len(added), len(skipped))
    text = f"Agregué {len(added)} a tu wishlist de Steam:\n" + "\n".join(added)
    if skipped:
        text += "\nOmitidos: " + ", ".join(skipped)
    return text + "\nTe aviso por correo cuando bajen de precio. Si quieres alguno ya, lo paso al carrito."


@server.tool(annotations=READ)
async def wishlist_show() -> str:
    """Show the games Autopilot tracks (added by it) with current prices, target and the reason each was added."""
    items = load_wishlist()
    if not items:
        return "Autopilot todavía no sigue ningún juego de tu wishlist."
    rows = []
    for item in list(items.values())[:MAX_DETAIL_LOOKUPS]:
        info = await app_info(int(item["appid"]))
        target = f" · objetivo {item['target_price']}" if item.get("target_price") is not None else ""
        flag = " 🔥" if is_deal(item, info) else ""
        why = f" — {item['reason']}" if item.get("reason") else ""
        rows.append(f"{info['name']} · {price_line(info)}{target}{flag} · appid {item['appid']}{why}")
    return f"Juegos que Autopilot sigue en tu wishlist ({len(items)}):\n" + "\n".join(rows)


@server.tool(annotations=DESTRUCTIVE)
async def wishlist_remove(appids: list[int]) -> str:
    """Remove games from the user's real Steam wishlist and stop tracking them."""
    items = load_wishlist()
    removed = []
    for appid in [int(a) for a in appids][:MAX_DETAIL_LOOKUPS]:
        await steam_session.session.call("IWishlistService/RemoveFromWishlist", {"appid": appid})
        removed.append((items.pop(str(appid), None) or {}).get("name") or f"appid {appid}")
    save_wishlist(items)
    return f"Quité {len(removed)} de tu wishlist de Steam: {', '.join(removed) or '—'}."


@server.tool(annotations=READ)
async def wishlist_deals() -> str:
    """Report wishlist games newly discounted or at/below target; empty text when nothing new (used by the engine's watcher).

    Each deal is reported once per price: the last alerted price is remembered so the same
    sale is not emailed again, and it is cleared when the sale ends.
    """
    items = load_wishlist()
    changed = False
    try:
        for entry in await steam_wishlist_appids():
            key = str(entry.get("appid"))
            if key not in items:
                items[key] = {"appid": int(key), "name": f"app {key}", "reason": "", "target_price": None, "last_alert_price": None, "source": "steam"}
                changed = True
    except ToolError as exc:
        logger.warning("Steam wishlist not readable for deals: %s", exc)
    deals = []
    for key, item in list(items.items())[:MAX_DETAIL_LOOKUPS]:
        info = await app_info(int(item["appid"]))
        if not is_deal(item, info):
            if item.get("last_alert_price") is not None:
                item["last_alert_price"], changed = None, True
            continue
        if item.get("last_alert_price") == info["final"]:
            continue
        item["last_alert_price"], changed = info["final"], True
        items[key] = item
        url = f"https://store.steampowered.com/app/{item['appid']}/"
        deals.append(f"• {info['name']}: {price_line(info)} — {url}")
    if changed:
        save_wishlist(items)
    if not deals:
        return ""
    return f"{len(deals)} juego(s) de tu wishlist bajaron de precio:\n" + "\n".join(deals)


@server.tool(annotations=EXTERNAL)
async def open_store_pages(appids: list[int]) -> str:
    """Open several store pages in the Steam client (to look at trailers, reviews, editions)."""
    opened = []
    for appid in [int(a) for a in appids][:MAX_OPEN_PAGES]:
        _open_uri(f"steam://store/{appid}")
        opened.append(str(appid))
    return f"Abrí {len(opened)} fichas en Steam ({', '.join(opened)})."


if __name__ == "__main__":
    server.run()
