"""xAI Grok and DeepSeek brains (OpenAI-compatible): request shape, tool calls, reasoning echo, errors (no network)."""

import json
import logging

import httpx
import pytest

from backend.processors import brains

logger = logging.getLogger(__name__)

TOOLS = [{"name": "steam__owned_games", "description": "games", "input_schema": {"type": "object", "properties": {}}}]
"""One MCP tool in Anthropic format."""


@pytest.fixture
def capture(monkeypatch):
    """Mock the HTTP client; record requests and answer with a scripted message."""
    seen: list[httpx.Request] = []
    reply = {"message": {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "steam__owned_games", "arguments": "{}"}}],
                         "reasoning_content": "pienso en sus juegos"}}

    def handler(request: httpx.Request) -> httpx.Response:
        """Store the request and return the scripted choice."""
        seen.append(request)
        return httpx.Response(200, json={"choices": [reply]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(brains.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("GROK_API_KEY", "xai-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test")
    brains.get_secret.cache_clear()
    yield seen, reply
    brains.get_secret.cache_clear()


def test_parse_model_accepts_new_providers():
    """grok: and deepseek: prefixes are valid model ids."""
    assert brains.parse_model("grok:grok-4.7") == ("grok", "grok-4.7")
    assert brains.parse_model("deepseek:deepseek-v4-pro") == ("deepseek", "deepseek-v4-pro")
    assert isinstance(brains.brain_for("grok"), brains.CompatibleBrain)


@pytest.mark.asyncio
async def test_grok_request_and_tool_call(capture):
    """Grok gets Bearer auth, the model, the system prompt and tools at api.x.ai; tool calls come back as tool_use."""
    seen, _ = capture
    reply = await brains.brain_for("grok").step("grok-4.7", "sys", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    request = seen[0]
    body = json.loads(request.content)
    assert str(request.url) == "https://api.x.ai/v1/chat/completions" and request.headers["Authorization"] == "Bearer xai-test"
    assert body["model"] == "grok-4.7" and body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["tools"][0]["function"]["name"] == "steam__owned_games" and body["max_tokens"] == 1000
    assert reply.stop_reason == "tool_use" and reply.content[0]["name"] == "steam__owned_games"


@pytest.mark.asyncio
async def test_deepseek_echoes_reasoning_in_tool_turns(capture):
    """DeepSeek's reasoning_content is kept and sent back with the assistant tool-call turn; Grok never gets it."""
    seen, _ = capture
    first = await brains.brain_for("deepseek").step("deepseek-v4-pro", "sys", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    assert first.content[0]["_reasoning"] == "pienso en sus juegos"
    history = [
        {"role": "user", "content": "hola"},
        {"role": "assistant", "content": first.content},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "163 juegos"}]},
    ]
    await brains.brain_for("deepseek").step("deepseek-v4-pro", "sys", TOOLS, history, 1000)
    sent = json.loads(seen[1].content)["messages"]
    assert str(seen[1].url) == "https://api.deepseek.com/chat/completions"
    assert sent[2]["reasoning_content"] == "pienso en sus juegos" and sent[3]["role"] == "tool"
    assert "reasoning_content" not in brains.to_openai("sys", history)[2]
    assert "_reasoning" not in json.dumps(brains.to_anthropic(history))


@pytest.mark.asyncio
async def test_missing_key_is_user_safe(monkeypatch):
    """Without the key the error names the Key Vault secret."""
    monkeypatch.setenv("GROK_API_KEY", "")
    brains.get_secret.cache_clear()
    with pytest.raises(brains.BrainError) as info:
        await brains.brain_for("grok").step("grok-4.7", "sys", [], [{"role": "user", "content": "hola"}], 10)
    assert "GROK-API-KEY" in str(info.value)
