"""Frontend layer: local assets resolve, script order, safe rendering and connector phrases."""

import json
import logging
import re
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder."""

FRONTEND_DIR = APP_DIR / "frontend"
"""Static frontend served by the pywebview window."""

INDEX_HTML = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
"""The single page of the desktop window."""

APP_JS = (FRONTEND_DIR / "js" / "app.js").read_text(encoding="utf-8")
"""Main frontend script."""


@pytest.mark.parametrize("ref", re.findall(r'(?:src|href)="([^"#:]+)"', INDEX_HTML))
def test_local_assets_exist(ref):
    """Every local script, stylesheet and image referenced by index.html exists."""
    assert (FRONTEND_DIR / ref).is_file(), f"missing frontend asset {ref}"


def test_sanitizer_loads_before_app():
    """DOMPurify and safeHtml.js load before app.js so model text is always sanitized."""
    purify = INDEX_HTML.find("purify.min.js")
    safe = INDEX_HTML.find("js/safeHtml.js")
    app = INDEX_HTML.find("js/app.js")
    assert -1 < purify < safe < app


def test_no_innerhtml_append():
    """Containers are never extended with `innerHTML +=` (XSS and listener loss)."""
    code = re.sub(r"/\*.*?\*/", "", APP_JS, flags=re.S)
    code = re.sub(r"^\s*//.*$", "", code, flags=re.M)
    assert not re.search(r"innerHTML\s*\+=", code)


def test_every_enabled_connector_has_a_thinking_phrase():
    """Each enabled MCP server in the registry has its own thinking phrase in every language of i18n.js."""
    registry = json.loads((APP_DIR / "config" / "mcp_servers.json").read_text(encoding="utf-8"))["servers"]
    i18n = (APP_DIR / "frontend" / "js" / "i18n.js").read_text(encoding="utf-8")
    blocks = re.findall(r"serverPhrases: \{(.*?)\},", i18n, re.S)
    assert len(blocks) == 2, "serverPhrases must exist for English and Spanish"
    enabled = {name for name, spec in registry.items() if spec.get("enabled", True)}
    for block in blocks:
        keys = set(re.findall(r"(\w+):\s*'", block))
        assert enabled <= keys, f"connectors without a phrase: {sorted(enabled - keys)}"
