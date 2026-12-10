"""Model providers for the agent loop: Anthropic, Azure OpenAI, Google Gemini, xAI, DeepSeek, Kimi, MAI and Zhipu.

The thread history is stored in Anthropic's block format (text / tool_use / tool_result).
Each brain converts that history to its provider's format, calls the model with the MCP
tools, and returns the reply as Anthropic-style blocks, so the loop and the UI never care
which provider answered. Provider-only data (Gemini thought signatures) travels in block
keys that start with `_` and is stripped for the other providers.
"""

import json
import os
import uuid
from dataclasses import dataclass
from typing import Any

import anthropic
import httpx

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.settings import (
    ANTHROPIC_KEY_ENV,
    AZURE_OPENAI_ENDPOINT_ENV,
    AZURE_OPENAI_KEY_ENV,
    GEMINI_KEY_ENV,
    get_secret,
    get_settings,
)

logger = get_logger("brains")

PROVIDERS = ("anthropic", "openai", "gemini", "grok", "deepseek", "kimi", "msft", "zhipu")
"""Supported provider prefixes in model ids (`provider:model`)."""

COMPATIBLE_PROVIDERS = module_value("brains", "compatible_providers")
"""OpenAI-compatible providers (same as Ignite Chat): base-URL env var, default URL, secret env name, display name."""

COMPATIBLE_PROVIDER_OPTIONS = module_value("brains", "compatible_provider_options")
"""Provider-specific OpenAI-compatible API settings (headers, token key and optional GLM thinking)."""

GEMINI_URL = module_value("brains", "gemini_url")
"""Gemini generateContent endpoint (key in header)."""

HTTP_TIMEOUT_SECONDS = module_value("brains", "http_timeout_seconds")
"""Timeout of one model call over HTTP."""

MODEL_LABELS = module_value("brains", "model_labels")
"""Friendly names shown in the model picker."""


class BrainError(RuntimeError):
    """A provider call failed; the message is safe to show to the user."""


@dataclass
class BrainReply:
    """One model turn as Anthropic-style blocks."""

    content: list[dict[str, Any]]
    stop_reason: str


def parse_model(spec: str) -> tuple[str, str]:
    """Split `provider:model` (bare ids default to anthropic)."""
    provider, _, model = (spec or "").partition(":")
    if not model:
        return "anthropic", provider
    if provider not in PROVIDERS:
        raise BrainError(tr("brain_unknown_provider", provider=provider))
    return provider, model


def model_catalog() -> list[dict[str, str]]:
    """Return the selectable models from settings with labels."""
    catalog = []
    for spec in get_settings().models:
        provider, model = parse_model(spec)
        catalog.append({"id": f"{provider}:{model}", "provider": provider, "model": model, "label": MODEL_LABELS.get(model, model)})
    return catalog


def _tool_names_by_id(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Map tool_use ids to tool names across the history (Gemini needs names in responses)."""
    names = {}
    for message in messages:
        if message.get("role") == "assistant" and isinstance(message.get("content"), list):
            for block in message["content"]:
                if block.get("type") == "tool_use":
                    names[block["id"]] = block["name"]
    return names


def _result_text(block: dict[str, Any]) -> str:
    """Return a tool_result's content as text."""
    content = block.get("content", "")
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content)


# ---------------------------------------------------------------- Anthropic

def to_anthropic(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the fields the Messages API accepts (history may come from other providers)."""
    clean = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            clean.append({"role": message["role"], "content": content})
            continue
        blocks = []
        for block in content or []:
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                blocks.append({"type": "text", "text": block["text"]})
            elif kind == "tool_use":
                blocks.append({"type": "tool_use", "id": block["id"], "name": block["name"], "input": block.get("input") or {}})
            elif kind == "tool_result":
                blocks.append({"type": "tool_result", "tool_use_id": block["tool_use_id"], "content": _result_text(block), "is_error": bool(block.get("is_error"))})
        if blocks:
            clean.append({"role": message["role"], "content": blocks})
    return clean


class AnthropicBrain:
    """Claude through the official SDK."""

    def __init__(self) -> None:
        """Create the async client with the Key Vault key."""
        self.client = anthropic.AsyncAnthropic(api_key=get_secret(ANTHROPIC_KEY_ENV))

    async def step(self, model: str, system: str, tools: list[dict], messages: list[dict], max_tokens: int) -> BrainReply:
        """Run one Claude turn."""
        try:
            response = await self.client.messages.create(
                model=model, max_tokens=max_tokens, system=system, tools=tools, messages=to_anthropic(messages),
            )
        except anthropic.APIError as exc:
            logger.error("Claude call failed: %s", exc)
            raise BrainError(tr("brain_failed", name="Claude", detail=getattr(exc, "message", str(exc))[:300])) from exc
        blocks = [block.model_dump(exclude_none=True) for block in response.content]
        kept = to_anthropic([{"role": "assistant", "content": blocks}])
        if not kept:
            logger.warning("Claude returned no usable content (stop_reason=%s, blocks=%s)", response.stop_reason, [b.get("type") for b in blocks])
        return BrainReply(kept[0]["content"] if kept else [], response.stop_reason or "end_turn")


# ---------------------------------------------------------------- Azure OpenAI

def to_openai(system: str, messages: list[dict[str, Any]], echo_reasoning: bool = False) -> list[dict[str, Any]]:
    """Convert the history to Chat Completions messages.

    With `echo_reasoning` (DeepSeek), an assistant turn's `reasoning_content` kept in `_reasoning`
    is sent back, as DeepSeek's thinking mode requires within a tool-calling turn.
    """
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            out.append({"role": message["role"], "content": content})
            continue
        if message["role"] == "assistant":
            text = "\n".join(b["text"] for b in content if b.get("type") == "text" and b.get("text"))
            calls = [
                {"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                for b in content if b.get("type") == "tool_use"
            ]
            entry: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                entry["tool_calls"] = calls
            reasoning = next((b["_reasoning"] for b in content if b.get("_reasoning")), "")
            if echo_reasoning and reasoning:
                entry["reasoning_content"] = reasoning
            out.append(entry)
        else:
            for block in content:
                if block.get("type") == "tool_result":
                    out.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": _result_text(block)})
                elif block.get("type") == "text":
                    out.append({"role": "user", "content": block.get("text", "")})
    return out


def from_openai(message: dict[str, Any]) -> BrainReply:
    """Convert a Chat Completions message to Anthropic-style blocks."""
    blocks: list[dict[str, Any]] = []
    if message.get("content"):
        blocks.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        try:
            arguments = json.loads(call["function"].get("arguments") or "{}")
        except ValueError as exc:
            logger.warning("Tool call %s has invalid JSON arguments (%s); sending {}", call["function"].get("name"), exc)
            arguments = {}
        blocks.append({"type": "tool_use", "id": call.get("id") or f"call_{uuid.uuid4().hex[:16]}", "name": call["function"]["name"], "input": arguments})
    if message.get("reasoning_content") and blocks:
        blocks[0]["_reasoning"] = message["reasoning_content"]
    return BrainReply(blocks, "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn")


def openai_target(endpoint: str, model: str) -> tuple[str, dict[str, str]]:
    """Return (url, query params) for the v1 API (`.../openai/v1`) or the classic deployments API."""
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/openai/v1"):
        return f"{endpoint}/chat/completions", {}
    base = endpoint.split("/openai", 1)[0]
    return f"{base}/openai/deployments/{model}/chat/completions", {"api-version": get_settings().azure_openai_api_version}


def responses_url(endpoint: str) -> str:
    """Return the Responses API URL; it only exists on the v1 surface (`.../openai/v1/responses`)."""
    return f"{endpoint.rstrip('/').split('/openai', 1)[0]}/openai/v1/responses"


def to_responses(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert the history to Responses API input items.

    Reasoning items kept in `_openai_reasoning` go back before the turn's function calls:
    with `store: false`, reasoning models need their encrypted reasoning within a tool-calling turn.
    """
    items: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            items.append({"role": message["role"], "content": content})
            continue
        if message["role"] == "assistant":
            for block in content:
                items.extend(block.get("_openai_reasoning") or [])
            text = "\n".join(b["text"] for b in content if b.get("type") == "text" and b.get("text"))
            if text:
                items.append({"role": "assistant", "content": text})
            items.extend(
                {"type": "function_call", "call_id": b["id"], "name": b["name"], "arguments": json.dumps(b.get("input") or {})}
                for b in content if b.get("type") == "tool_use"
            )
        else:
            for block in content:
                if block.get("type") == "tool_result":
                    items.append({"type": "function_call_output", "call_id": block["tool_use_id"], "output": _result_text(block)})
                elif block.get("type") == "text":
                    items.append({"role": "user", "content": block.get("text", "")})
    return items


def from_responses(data: dict[str, Any]) -> BrainReply:
    """Convert a Responses API result to Anthropic-style blocks (reasoning items ride on the first block)."""
    blocks: list[dict[str, Any]] = []
    reasoning: list[dict[str, Any]] = []
    for item in data.get("output") or []:
        kind = item.get("type")
        if kind == "reasoning":
            reasoning.append({k: item[k] for k in ("type", "id", "summary", "encrypted_content") if k in item})
        elif kind == "message":
            text = "".join(part.get("text", "") for part in item.get("content") or [] if part.get("type") == "output_text")
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind == "function_call":
            try:
                arguments = json.loads(item.get("arguments") or "{}")
            except ValueError as exc:
                logger.warning("Tool call %s has invalid JSON arguments (%s); sending {}", item.get("name"), exc)
                arguments = {}
            blocks.append({"type": "tool_use", "id": item.get("call_id") or f"call_{uuid.uuid4().hex[:16]}", "name": item["name"], "input": arguments})
    if reasoning and blocks:
        blocks[0]["_openai_reasoning"] = reasoning
    if any(b["type"] == "tool_use" for b in blocks):
        return BrainReply(blocks, "tool_use")
    return BrainReply(blocks, "max_tokens" if data.get("status") == "incomplete" else "end_turn")


def _azure_brain_error(exc: Exception) -> BrainError:
    """Log Azure failures and return a localized message for throttling."""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == httpx.codes.TOO_MANY_REQUESTS:
        logger.warning("Azure OpenAI rate limited the model call")
        return BrainError(tr("brain_rate_limited", name="Azure OpenAI"))
    detail = exc.response.text if isinstance(exc, httpx.HTTPStatusError) else str(exc)
    logger.error("Azure OpenAI call failed: %s", detail[:200])
    return BrainError(tr("brain_failed", name="Azure OpenAI", detail=detail[:200]))


class OpenAIBrain:
    """Azure OpenAI (Foundry) with function calling; model id = deployment name.

    Chat Completions by default; deployments in `openai_responses_models` use the Responses API.
    """

    async def step(self, model: str, system: str, tools: list[dict], messages: list[dict], max_tokens: int) -> BrainReply:
        """Run one Azure OpenAI turn."""
        endpoint = get_secret(AZURE_OPENAI_ENDPOINT_ENV).rstrip("/")
        key = get_secret(AZURE_OPENAI_KEY_ENV)
        if not (endpoint and key):
            raise BrainError(tr("brain_azure_not_configured"))
        if model in get_settings().openai_responses_models:
            return await self._responses_step(endpoint, key, model, system, tools, messages, max_tokens)
        body: dict[str, Any] = {
            "messages": to_openai(system, messages),
            "tools": [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools],
        }
        token_key = "max_completion_tokens" if model.startswith(("gpt-5", "gpt-6", "o")) else "max_tokens"
        body[token_key] = max_tokens
        url, params = openai_target(endpoint, model)
        if "/openai/v1" in url:
            body["model"] = model
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = await client.post(url, params=params, json=body, headers={"api-key": key})
            response.raise_for_status()
            message = response.json()["choices"][0]["message"]
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            raise _azure_brain_error(exc) from exc
        return from_openai(message)

    async def _responses_step(
        self, endpoint: str, key: str, model: str, system: str, tools: list[dict], messages: list[dict], max_tokens: int,
    ) -> BrainReply:
        """Run one turn through the Responses API (stateless: `store` off, encrypted reasoning echoed back)."""
        body: dict[str, Any] = {
            "model": model,
            "instructions": system,
            "input": to_responses(messages),
            "tools": [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["input_schema"]} for t in tools],
            "max_output_tokens": max_tokens,
            "store": False,
            "include": ["reasoning.encrypted_content"],
        }
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = await client.post(responses_url(endpoint), json=body, headers={"api-key": key})
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise _azure_brain_error(exc) from exc
        return from_responses(data)


# ---------------------------------------------------------------- xAI Grok / DeepSeek (OpenAI-compatible)

class CompatibleBrain:
    """OpenAI-compatible Chat Completions with function calling (xAI Grok, DeepSeek), as in Ignite Chat."""

    def __init__(self, provider: str) -> None:
        """Resolve the base URL, key and display name of the provider."""
        url_env, default_url, secret, name = COMPATIBLE_PROVIDERS[provider]
        self.provider = provider
        self.name = name
        self.base_url = (os.getenv(url_env, "").strip() or default_url).rstrip("/")
        self.secret = secret
        self.options = COMPATIBLE_PROVIDER_OPTIONS.get(provider, {})

    def _base_url_for_model(self, model: str) -> str:
        """Return a model-specific endpoint when the provider defines one in configuration."""
        prefix = str(self.options.get("coding_model_prefix") or "")
        endpoint_env = str(self.options.get("coding_base_url_env") or "")
        default = str(self.options.get("coding_base_url_default") or "")
        if prefix and endpoint_env and model.startswith(prefix):
            return (os.getenv(endpoint_env, "").strip() or default).rstrip("/")
        return self.base_url

    async def step(self, model: str, system: str, tools: list[dict], messages: list[dict], max_tokens: int) -> BrainReply:
        """Run one turn."""
        key = get_secret(self.secret)
        if not key:
            raise BrainError(tr("brain_not_configured", name=self.name, key_name=self.secret.replace("_", "-")))
        body: dict[str, Any] = {
            "model": model,
            "messages": to_openai(system, messages, echo_reasoning=bool(self.options.get("echo_reasoning"))),
        }
        body[str(self.options.get("token_parameter") or "max_tokens")] = max_tokens
        if self.options.get("extra_body"):
            body.update(self.options["extra_body"])
        if str(self.options.get("coding_model_prefix") or "") and model.startswith(str(self.options["coding_model_prefix"])):
            body.update(self.options.get("coding_extra_body") or {})
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools]
        headers = {str(self.options.get("auth_header") or "Authorization"): key if self.options.get("auth_header") == "api-key" else f"Bearer {key}"}
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = await client.post(f"{self._base_url_for_model(model)}/chat/completions", json=body, headers=headers)
            response.raise_for_status()
            message = response.json()["choices"][0]["message"]
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            detail = exc.response.text[:200] if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            logger.error("%s call failed: %s", self.name, detail)
            raise BrainError(tr("brain_failed", name=self.name, detail=detail[:200])) from exc
        return from_openai(message)


# ---------------------------------------------------------------- Gemini

GEMINI_UNSUPPORTED_SCHEMA_KEYS = frozenset(module_value("brains", "gemini_unsupported_schema_keys"))
"""JSON-schema keys removed for Gemini's `parameters` (OpenAPI subset) fallback."""


def gemini_schema(schema: Any) -> Any:
    """Reduce a JSON schema to the subset Gemini's `parameters` accepts (nullable anyOf → nullable)."""
    if isinstance(schema, list):
        return [gemini_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    variants = schema.get("anyOf")
    if isinstance(variants, list):
        non_null = [v for v in variants if v.get("type") != "null"]
        if len(non_null) == 1:
            merged = {**gemini_schema(non_null[0]), "nullable": True}
            if schema.get("description"):
                merged["description"] = schema["description"]
            return merged
    return {key: gemini_schema(value) for key, value in schema.items() if key not in GEMINI_UNSUPPORTED_SCHEMA_KEYS}


def to_gemini(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert the history to Gemini contents (functionCall / functionResponse, signatures kept)."""
    names = _tool_names_by_id(messages)
    contents: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        role = "model" if message["role"] == "assistant" else "user"
        if isinstance(content, str):
            contents.append({"role": role, "parts": [{"text": content}]})
            continue
        parts = []
        for block in content or []:
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                part: dict[str, Any] = {"text": block["text"]}
            elif kind == "tool_use":
                part = {"functionCall": {"name": block["name"], "args": block.get("input") or {}}}
            elif kind == "tool_result":
                response = {"content": _result_text(block), "is_error": bool(block.get("is_error"))}
                part = {"functionResponse": {"name": names.get(block["tool_use_id"], "tool"), "response": response}}
            else:
                continue
            if block.get("_gemini_signature"):
                part["thoughtSignature"] = block["_gemini_signature"]
            parts.append(part)
        if parts:
            contents.append({"role": role, "parts": parts})
    return contents


def from_gemini(payload: dict[str, Any]) -> BrainReply:
    """Convert a Gemini response to Anthropic-style blocks (ids generated, signatures kept)."""
    candidate = (payload.get("candidates") or [{}])[0]
    blocks: list[dict[str, Any]] = []
    for part in candidate.get("content", {}).get("parts", []):
        if part.get("thought"):
            continue
        if "functionCall" in part:
            call = part["functionCall"]
            block = {"type": "tool_use", "id": call.get("id") or f"call_{uuid.uuid4().hex[:16]}", "name": call["name"], "input": call.get("args") or {}}
        elif part.get("text"):
            block = {"type": "text", "text": part["text"]}
        else:
            continue
        if part.get("thoughtSignature"):
            block["_gemini_signature"] = part["thoughtSignature"]
        blocks.append(block)
    return BrainReply(blocks, "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn")


class GeminiBrain:
    """Google Gemini generateContent with function calling."""

    async def _post(self, model: str, body: dict[str, Any], key: str) -> httpx.Response:
        """POST one generateContent request."""
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            return await client.post(GEMINI_URL.format(model=model), json=body, headers={"x-goog-api-key": key})

    async def step(self, model: str, system: str, tools: list[dict], messages: list[dict], max_tokens: int) -> BrainReply:
        """Run one Gemini turn (full JSON schema first, OpenAPI-subset schema as fallback)."""
        key = get_secret(GEMINI_KEY_ENV)
        if not key:
            raise BrainError(tr("brain_not_configured", name="Gemini", key_name="GEMINI-API-KEY"))
        base = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": to_gemini(messages),
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        declarations = [{"name": t["name"], "description": t["description"], "parametersJsonSchema": t["input_schema"]} for t in tools]
        try:
            response = await self._post(model, {**base, "tools": [{"functionDeclarations": declarations}]}, key)
            if response.status_code == 400 and "parametersJsonSchema" in response.text:
                fallback = [{"name": t["name"], "description": t["description"], "parameters": gemini_schema(t["input_schema"])} for t in tools]
                response = await self._post(model, {**base, "tools": [{"functionDeclarations": fallback}]}, key)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            detail = exc.response.text[:200] if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            logger.error("Gemini call failed: %s", detail)
            raise BrainError(tr("brain_failed", name="Gemini", detail=detail[:200])) from exc
        return from_gemini(payload)


def brain_for(provider: str):
    """Return a brain instance for a provider."""
    if provider == "anthropic":
        return AnthropicBrain()
    if provider == "openai":
        return OpenAIBrain()
    if provider == "gemini":
        return GeminiBrain()
    if provider in COMPATIBLE_PROVIDERS:
        return CompatibleBrain(provider)
    raise BrainError(tr("brain_unknown_provider", provider=provider))
