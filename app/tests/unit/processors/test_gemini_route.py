"""Keep Gemini Developer API credentials separate from the extraction gateway."""

import logging
from urllib.parse import urlsplit

import httpx
import pytest

from backend.core.module_config import module_value
from backend.processors import brains

logger = logging.getLogger(__name__)


@pytest.mark.parametrize("section,field", [
    ("brains", "gemini_url"),
    ("memory", "gemini_embed_url"),
    ("voice_processor", "gemini_generate_url"),
    ("vision", "gemini_url"),
])
def test_gemini_endpoint(section, field):
    """All Gemini adapters use the public Developer API over HTTPS."""
    endpoint = urlsplit(module_value(section, field))
    assert (endpoint.scheme, endpoint.netloc) == ("https", "generativelanguage.googleapis.com")
    assert not endpoint.query


@pytest.mark.asyncio
async def test_gemini_authentication(monkeypatch):
    """Use a dummy API key in a header without gateway or Vertex credentials."""
    async def capture(self, url, *, headers, json):
        """Capture the outgoing request without making a network connection."""
        assert headers == {"x-goog-api-key": "mock-key"}
        assert "mock-key" not in url
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", capture)
    response = await brains.GeminiBrain()._post("mock-model", {}, "mock-key")
    assert response.status_code == 200
