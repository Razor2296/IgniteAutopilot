"""Provider translation: Anthropic sanitizing, OpenAI and Gemini function calling (no network)."""

import logging
from types import SimpleNamespace

import pytest

from backend.core.settings import get_settings
from backend.processors.brains import (
    AnthropicBrain,
    BrainError,
    from_gemini,
    from_openai,
    gemini_schema,
    model_catalog,
    openai_target,
    parse_model,
    to_anthropic,
    to_gemini,
    to_openai,
)

logger = logging.getLogger(__name__)

HISTORY = [
    {"role": "user", "content": "¿Cómo está mi equipo?"},
    {"role": "assistant", "content": [
        {"type": "text", "text": "Reviso."},
        {"type": "tool_use", "id": "t1", "name": "system__system_health", "input": {}, "_gemini_signature": "sig-1"},
    ]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "RAM 96%", "is_error": False}]},
]
"""A history with one tool round trip, as stored in a thread."""


def test_parse_model_and_catalog(monkeypatch):
    """`provider:model` splits; bare ids are Claude; the catalog labels known models."""
    assert parse_model("gemini:gemini-3.8-flash") == ("gemini", "gemini-3.8-flash")
    assert parse_model("claude-sonnet-5-5") == ("anthropic", "claude-sonnet-5-5")
    with pytest.raises(BrainError):
        parse_model("mystery:model")
    monkeypatch.setenv("AUTOPILOT_MODELS", "anthropic:claude-opus-5-5,openai:gpt-4.1-mini")
    get_settings.cache_clear()
    assert [m["label"] for m in model_catalog()] == ["Claude Opus 5.5", "GPT-4.1 Mini"]


def test_anthropic_drops_foreign_fields():
    """Gemini signatures and unknown keys never reach the Messages API."""
    clean = to_anthropic(HISTORY)
    assert clean[1]["content"][1] == {"type": "tool_use", "id": "t1", "name": "system__system_health", "input": {}}
    assert clean[2]["content"][0]["content"] == "RAM 96%"


@pytest.mark.asyncio
async def test_claude_reply_with_only_empty_blocks_is_an_empty_reply():
    """Claude answering with an empty text block (or only block types we do not keep) gives [] instead of IndexError."""
    brain = AnthropicBrain.__new__(AnthropicBrain)
    empty_text = SimpleNamespace(model_dump=lambda exclude_none: {"type": "text", "text": ""})

    async def create(**kwargs):
        """Scripted Messages API answer."""
        return SimpleNamespace(content=[empty_text], stop_reason="end_turn")

    brain.client = SimpleNamespace(messages=SimpleNamespace(create=create))
    reply = await brain.step("claude-sonnet-5-5", "", [], HISTORY, 100)
    assert reply.content == [] and reply.stop_reason == "end_turn"


def test_openai_roundtrip():
    """History becomes system/user/assistant(tool_calls)/tool messages; replies become blocks."""
    messages = to_openai("SYS", HISTORY)
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool"]
    assert messages[2]["tool_calls"][0]["function"] == {"name": "system__system_health", "arguments": "{}"}
    assert messages[3] == {"role": "tool", "tool_call_id": "t1", "content": "RAM 96%"}
    reply = from_openai({"content": None, "tool_calls": [{"id": "c9", "function": {"name": "workspace__list_dir", "arguments": "{\"path\": \"C:/x\"}"}}]})
    assert reply.stop_reason == "tool_use"
    assert reply.content == [{"type": "tool_use", "id": "c9", "name": "workspace__list_dir", "input": {"path": "C:/x"}}]


def test_openai_target_supports_v1_and_classic_endpoints():
    """`.../openai/v1` posts to /chat/completions (model in body); classic uses deployments + api-version."""
    url, params = openai_target("https://res.openai.azure.com/openai/v1/", "gpt-4.1-mini")
    assert url == "https://res.openai.azure.com/openai/v1/chat/completions" and params == {}
    url, params = openai_target("https://res.openai.azure.com/", "gpt-4.1-mini")
    assert url == "https://res.openai.azure.com/openai/deployments/gpt-4.1-mini/chat/completions" and "api-version" in params


def test_gemini_roundtrip_keeps_signatures_and_names():
    """functionResponse carries the tool name; thought signatures are echoed back."""
    contents = to_gemini(HISTORY)
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    call_part = contents[1]["parts"][1]
    assert call_part["functionCall"]["name"] == "system__system_health" and call_part["thoughtSignature"] == "sig-1"
    assert contents[2]["parts"][0]["functionResponse"]["name"] == "system__system_health"
    reply = from_gemini({"candidates": [{"content": {"parts": [
        {"text": "pensando", "thought": True},
        {"functionCall": {"name": "spotify__search", "args": {"query": "rock"}}, "thoughtSignature": "sig-2"},
    ]}}]})
    assert reply.stop_reason == "tool_use"
    block = reply.content[0]
    assert block["name"] == "spotify__search" and block["_gemini_signature"] == "sig-2" and block["id"].startswith("call_")


def test_gemini_schema_fallback_simplifies_nullable():
    """The OpenAPI-subset fallback drops unsupported keys and turns `X | None` into nullable."""
    schema = {"type": "object", "title": "Args", "additionalProperties": False, "properties": {
        "uris": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}], "default": None, "title": "Uris"},
    }}
    reduced = gemini_schema(schema)
    assert "title" not in reduced and "additionalProperties" not in reduced
    assert reduced["properties"]["uris"] == {"type": "array", "items": {"type": "string"}, "nullable": True}
