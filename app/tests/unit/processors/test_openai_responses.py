"""Azure OpenAI Responses API (GPT-6.1 Sol): routing, input items, reasoning echo, stop reasons (no network)."""

import json
import logging

import httpx
import pytest

from backend.core.settings import get_settings
from backend.processors import brains

logger = logging.getLogger(__name__)

TOOLS = [{"name": "system__system_health", "description": "health", "input_schema": {"type": "object", "properties": {}}}]
"""One MCP tool in Anthropic format."""

REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc-1"}
"""An encrypted reasoning item as the Responses API returns it with `store: false`."""

HISTORY = [
    {"role": "user", "content": "¿Cómo está mi equipo?"},
    {"role": "assistant", "content": [
        {"type": "text", "text": "Reviso.", "_openai_reasoning": [REASONING]},
        {"type": "tool_use", "id": "call_1", "name": "system__system_health", "input": {}},
    ]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "RAM 96%", "is_error": False}]},
]
"""A history with one tool round trip, as stored in a thread."""


@pytest.fixture
def capture(monkeypatch):
    """Mock the HTTP client; record requests and answer with a scripted Responses (or Chat Completions) body."""
    seen: list[httpx.Request] = []
    responses_body = {"status": "completed", "output": [
        REASONING,
        {"type": "function_call", "call_id": "call_2", "name": "system__system_health", "arguments": "{}"},
    ]}

    def handler(request: httpx.Request) -> httpx.Response:
        """Store the request and return the body matching the API that was called."""
        seen.append(request)
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json=responses_body)
        return httpx.Response(200, json={"choices": [{"message": {"content": "hola"}}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(brains.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.openai.azure.com/openai/v1")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-test")
    monkeypatch.setenv("AUTOPILOT_OPENAI_RESPONSES_MODELS", "gpt-6.1-sol")
    brains.get_secret.cache_clear()
    get_settings.cache_clear()
    yield seen
    brains.get_secret.cache_clear()
    get_settings.cache_clear()


def test_responses_url_from_v1_and_classic_endpoints():
    """Both endpoint styles map to the v1 Responses URL."""
    assert brains.responses_url("https://res.openai.azure.com/openai/v1/") == "https://res.openai.azure.com/openai/v1/responses"
    assert brains.responses_url("https://res.openai.azure.com/") == "https://res.openai.azure.com/openai/v1/responses"


def test_to_responses_items_and_reasoning_echo():
    """History becomes message / reasoning / function_call / function_call_output items, in order."""
    items = brains.to_responses(HISTORY)
    assert items[0] == {"role": "user", "content": "¿Cómo está mi equipo?"}
    assert items[1] == REASONING
    assert items[2] == {"role": "assistant", "content": "Reviso."}
    assert items[3] == {"type": "function_call", "call_id": "call_1", "name": "system__system_health", "arguments": "{}"}
    assert items[4] == {"type": "function_call_output", "call_id": "call_1", "output": "RAM 96%"}
    assert not any("_openai_reasoning" in json.dumps(item) for item in items)


def test_from_responses_text_and_stop_reasons():
    """Text replies end the turn; an incomplete response reports max_tokens; reasoning rides on the first block."""
    done = brains.from_responses({"status": "completed", "output": [
        REASONING, {"type": "message", "content": [{"type": "output_text", "text": "Todo bien."}]},
    ]})
    assert done.stop_reason == "end_turn" and done.content[0]["text"] == "Todo bien."
    assert done.content[0]["_openai_reasoning"] == [REASONING]
    cut = brains.from_responses({"status": "incomplete", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Todo"}]}]})
    assert cut.stop_reason == "max_tokens"


def test_other_providers_never_see_openai_reasoning():
    """Claude and Chat Completions drop the encrypted reasoning when the model changes mid-thread."""
    assert "_openai_reasoning" not in json.dumps(brains.to_anthropic(HISTORY))
    assert "enc-1" not in json.dumps(brains.to_openai("SYS", HISTORY))


@pytest.mark.asyncio
async def test_responses_model_routes_to_responses_api(capture):
    """A model in openai_responses_models posts to /openai/v1/responses statelessly with tools and encrypted reasoning."""
    reply = await brains.OpenAIBrain().step("gpt-6.1-sol", "SYS", TOOLS, HISTORY, 1000)
    request = capture[0]
    body = json.loads(request.content)
    assert str(request.url) == "https://res.openai.azure.com/openai/v1/responses" and request.headers["api-key"] == "az-test"
    assert body["model"] == "gpt-6.1-sol" and body["instructions"] == "SYS" and body["max_output_tokens"] == 1000
    assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
    assert body["tools"][0] == {"type": "function", "name": "system__system_health", "description": "health", "parameters": TOOLS[0]["input_schema"]}
    assert body["input"][1] == REASONING
    assert reply.stop_reason == "tool_use" and reply.content[0]["id"] == "call_2"
    assert reply.content[0]["_openai_reasoning"] == [REASONING]


@pytest.mark.asyncio
async def test_other_models_keep_chat_completions(capture):
    """Deployments outside the list keep using Chat Completions."""
    reply = await brains.OpenAIBrain().step("gpt-6.1-terra", "SYS", TOOLS, [{"role": "user", "content": "hola"}], 1000)
    assert str(capture[0].url) == "https://res.openai.azure.com/openai/v1/chat/completions"
    assert reply.content == [{"type": "text", "text": "hola"}]
