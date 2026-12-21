"""OpenAI-compatible brains: request shape, tool calls, configuration routing and errors (no network)."""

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
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test")
    monkeypatch.setenv("KIMI_API_KEY", "kimi-test")
    monkeypatch.setenv("MSFT_API_KEY", "msft-test")
    monkeypatch.setenv("ZHIPU_API_KEY", "zhipu-test")
    brains.get_secret.cache_clear()
    yield seen, reply
    brains.get_secret.cache_clear()


def test_parse_model_accepts_new_providers():
    """Compatible provider prefixes are valid model ids."""
    assert brains.parse_model("grok:grok-4.7") == ("grok", "grok-4.7")
    assert brains.parse_model("deepseek:deepseek-v4-pro") == ("deepseek", "deepseek-v4-pro")
    assert brains.parse_model("kimi:kimi-k3.1-pro") == ("kimi", "kimi-k3.1-pro")
    assert brains.parse_model("msft:MAI-Thinking-1") == ("msft", "MAI-Thinking-1")
    assert brains.parse_model("zhipu:glm-5.3-flashx") == ("zhipu", "glm-5.3-flashx")
    assert isinstance(brains.brain_for("grok"), brains.CompatibleBrain)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["perplexity/auto", "perplexity/glm-5.3-flash"])
async def test_perplexity_orchestrator(capture, model):
    """Preserve the catalog prefix and round-trip an MCP tool call."""
    seen, _ = capture
    provider, name = brains.parse_model(f"perplexity:{model}")
    reply = await brains.brain_for(provider).step(name, "sys", TOOLS, [{"role": "user", "content": "games"}], 1000)
    request = seen[0]
    assert str(request.url) == "https://api.perplexity.ai/orchestrator/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer pplx-test"
    body = json.loads(request.content)
    assert body["model"] == model
    assert body["tools"][0]["function"]["name"] == "steam__owned_games"
    assert reply.stop_reason == "tool_use"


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
async def test_kimi_msft_and_zhipu_use_their_configured_contracts(capture):
    """Kimi, MAI and GLM use their configured endpoint, authentication and token contracts."""
    seen, _ = capture
    await brains.brain_for("kimi").step("kimi-k3.1-pro", "sys", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    kimi = seen[-1]
    assert str(kimi.url) == "https://api.moonshot.ai/v1/chat/completions"
    assert kimi.headers["Authorization"] == "Bearer kimi-test"

    await brains.brain_for("msft").step("MAI-Thinking-1", "sys", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    msft = seen[-1]
    msft_body = json.loads(msft.content)
    assert str(msft.url).endswith("/mai/v1/chat/completions")
    assert msft.headers["api-key"] == "msft-test"
    assert msft_body["max_completion_tokens"] == 1000 and "max_tokens" not in msft_body

    await brains.brain_for("zhipu").step("glm-5.3-flashx", "sys", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    zhipu = seen[-1]
    zhipu_body = json.loads(zhipu.content)
    assert str(zhipu.url) == "https://api.z.ai/api/coding/paas/v4/chat/completions"
    assert zhipu.headers["Authorization"] == "Bearer zhipu-test"
    assert zhipu_body["thinking"] == {"type": "enabled"} and zhipu_body["reasoning_effort"] == "low"

    await brains.brain_for("zhipu").step("glm-4.5-flash", "sys", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    assert str(seen[-1].url) == "https://api.z.ai/api/paas/v4/chat/completions"


@pytest.mark.asyncio
async def test_missing_key_is_user_safe(monkeypatch):
    """Without the key the error names the Key Vault secret."""
    monkeypatch.setenv("GROK_API_KEY", "")
    brains.get_secret.cache_clear()
    with pytest.raises(brains.BrainError) as info:
        await brains.brain_for("grok").step("grok-4.7", "sys", [], [{"role": "user", "content": "hola"}], 10)
    assert "GROK-API-KEY" in str(info.value)
