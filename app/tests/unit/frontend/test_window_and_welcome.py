"""Cosmetics (2026-11-04): window fits the screen, composer always visible, straight send icon, welcome on new tasks."""

import logging
import re
from pathlib import Path

import pytest

from desktop import launcher

logger = logging.getLogger(__name__)

FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
"""Static frontend folder."""

INDEX = (FRONTEND / "index.html").read_text(encoding="utf-8")
"""Window page."""

APP_JS = (FRONTEND / "js" / "app.js").read_text(encoding="utf-8")
"""Main script."""

CSS = (FRONTEND / "css" / "app.css").read_text(encoding="utf-8")
"""Main stylesheet."""


@pytest.mark.parametrize(("screen", "size"), [((1536, 1024), (1320, 840)), ((1280, 720), (1152, 648)), ((1024, 600), (921, 540))])
def test_window_fits_the_screen(screen, size):
    """The window opens at the default size when it fits, otherwise at 90% of the screen, centered."""
    geometry = launcher.window_geometry(*screen)
    assert (geometry["width"], geometry["height"]) == size
    assert geometry["x"] + geometry["width"] <= screen[0] and geometry["y"] + geometry["height"] <= screen[1]
    assert geometry["min_size"][0] <= geometry["width"] and geometry["min_size"][1] <= geometry["height"]


def test_composer_never_shrinks_out_of_view():
    """Messages scroll inside the view; the composer keeps its height at any window size."""
    assert re.search(r"\.composer-wrap \{[^}]*flex-shrink: 0", CSS)
    assert re.search(r"\.messages \{[^}]*min-height: 0", CSS) and re.search(r"\.view \{[^}]*min-height: 0", CSS)


def test_layout_row_is_capped_to_the_window():
    """The app grid row is capped to the window, so a long welcome or thread list scrolls instead of pushing the composer off-screen."""
    assert re.search(r"#app \{[^}]*grid-template-rows: minmax\(0, 1fr\)", CSS)
    for selector in (r"\.main", r"\.sidebar", r"\.thread-list"):
        assert re.search(selector + r" \{[^}]*min-height: 0", CSS), selector


def test_send_icon_is_horizontal_and_filled():
    """Both send buttons use the WhatsApp-style horizontal arrow (no tilted outline)."""
    assert INDEX.count('class="send-icon"') == 2 and "M4 12 20 4l-6 16-2.5-6.5z" not in INDEX
    assert re.search(r"svg\.send-icon \{[^}]*fill: currentColor", CSS)


def test_new_task_shows_a_welcome_bubble():
    """An empty task greets the user by name and lists what Autopilot can do; it is never stored or sent."""
    assert 'id="welcome"' in INDEX and "function renderWelcome" in APP_JS and "L('welcomeCapabilities')" in APP_JS
    body = APP_JS.split("function renderWelcome", 1)[1].split("function renderEmptyTitle", 1)[0]
    assert "textContent" in body and "innerHTML" not in body
    assert "api('run'" not in body and "thread" not in body.lower()
