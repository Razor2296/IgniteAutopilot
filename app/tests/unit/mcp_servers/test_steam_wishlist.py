"""Steam wishlist and cart tools: real Steam calls, owned games skipped, deals once per price (no network)."""

import logging

import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.apps import steam_server

logger = logging.getLogger(__name__)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Isolated wishlist file and a fake store with mutable prices."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    prices = {10: {"final": 1999, "discount": 0}, 20: {"final": 999, "discount": 0}}

    async def fake_info(appid):
        """Return the fake price of an app."""
        price = prices.get(appid)
        if price is None:
            return {"name": f"app {appid}", "missing": True}
        return {"name": f"Game {appid}", "final": price["final"], "discount": price["discount"], "currency": "USD",
                "formatted": f"${price['final'] / 100:.2f}"}

    async def fake_owned():
        """The user owns app 20."""
        return {20}

    async def no_steam_wishlist():
        """The Steam wishlist itself is empty in these tests."""
        return []

    monkeypatch.setattr(steam_server, "app_info", fake_info)
    monkeypatch.setattr(steam_server, "_owned_appids", fake_owned)
    monkeypatch.setattr(steam_server, "steam_wishlist_appids", no_steam_wishlist)
    return prices


@pytest.fixture
def steam_calls(monkeypatch):
    """Record authenticated Steam service calls instead of sending them."""
    calls = []

    async def fake_call(path, data=None):
        """Store the call and answer like Steam."""
        calls.append((path, data or {}))
        return {}

    monkeypatch.setattr(steam_server.steam_session.session, "call", fake_call)
    return calls


@pytest.mark.asyncio
async def test_add_writes_steam_wishlist_and_skips_owned(store, steam_calls):
    """Only new, existing games reach Steam's AddToWishlist; they are tracked with their reason."""
    text = await steam_server.wishlist_add([10, 20, 99], reason="te gusta Tomb Raider")
    assert "Agregué 1" in text and "ya lo tienes" in text and "no existe" in text
    assert steam_calls == [("IWishlistService/AddToWishlist", {"appid": 10})]
    saved = steam_server.load_wishlist()
    assert list(saved) == ["10"] and saved["10"]["reason"] == "te gusta Tomb Raider"


@pytest.mark.asyncio
async def test_re_adding_keeps_reason_and_target(store, steam_calls):
    """Pushing an already tracked game to Steam keeps its reason and target price."""
    await steam_server.wishlist_add([10], reason="como Dishonored", target_price=60)
    await steam_server.wishlist_add([10])
    saved = steam_server.load_wishlist()["10"]
    assert saved["reason"] == "como Dishonored" and saved["target_price"] == 60


@pytest.mark.asyncio
async def test_add_to_cart_uses_default_package(store, steam_calls, monkeypatch):
    """The cart gets the app's default package; owned and unsellable apps are skipped."""

    async def fake_package(appid):
        """App 10 sells package 555; app 30 is free."""
        return (555, "Game 10") if appid == 10 else (None, f"Game {appid}")

    monkeypatch.setattr(steam_server, "purchase_package", fake_package)
    text = await steam_server.add_to_cart([10, 20, 30])
    assert "Agregué 1 al carrito" in text and "ya lo tienes" in text and "no se vende" in text
    path, data = steam_calls[0]
    assert path == "IAccountCartService/AddItemsToCart" and '"packageid": 555' in data["input_json"]


@pytest.mark.asyncio
async def test_deals_are_reported_once_per_price(store, steam_calls):
    """A sale is reported once, not again at the same price, and again after a new drop."""
    await steam_server.wishlist_add([10])
    assert await steam_server.wishlist_deals() == ""
    store[10] = {"final": 999, "discount": 50}
    first = await steam_server.wishlist_deals()
    assert "Game 10" in first and "-50%" in first
    assert await steam_server.wishlist_deals() == ""
    store[10] = {"final": 499, "discount": 75}
    assert "-75%" in await steam_server.wishlist_deals()


@pytest.mark.asyncio
async def test_target_price_counts_as_deal(store, steam_calls):
    """Reaching the target price is a deal even without a store discount."""
    await steam_server.wishlist_add([10], target_price=20)
    assert "Game 10" in await steam_server.wishlist_deals()


@pytest.mark.asyncio
async def test_deals_include_games_wishlisted_in_steam(store, monkeypatch):
    """Games the user wishlisted in Steam itself are watched too."""

    async def steam_list():
        """Steam reports app 10 on the user's wishlist."""
        return [{"appid": 10, "priority": 0}]

    monkeypatch.setattr(steam_server, "steam_wishlist_appids", steam_list)
    store[10] = {"final": 999, "discount": 50}
    assert "Game 10" in await steam_server.wishlist_deals()


@pytest.mark.asyncio
async def test_remove_calls_steam_and_drops_tracking(store, steam_calls):
    """Removing calls Steam's RemoveFromWishlist and stops tracking the game."""
    await steam_server.wishlist_add([10])
    assert "Game 10" in await steam_server.wishlist_remove([10])
    assert steam_calls[-1] == ("IWishlistService/RemoveFromWishlist", {"appid": 10})
    assert steam_server.load_wishlist() == {}


def test_wishlist_tool_risks():
    """Wishlist and cart writes run alone, removing asks, paying is external, deals is read-only."""
    assert resolve_risk(steam_server.OWN_ACCOUNT_WRITE) is Risk.WRITE
    assert resolve_risk(steam_server.DESTRUCTIVE) is Risk.DESTRUCTIVE
    assert resolve_risk(steam_server.EXTERNAL) is Risk.EXTERNAL
    assert resolve_risk(steam_server.READ) is Risk.READ
