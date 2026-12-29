"""Gemini helpers for documents: classify a file, analyze an image, extract a general contract.

Files go inline (base64) to `generateContent`; the key travels in the `x-goog-api-key`
header, never in the URL. JSON answers use `responseMimeType=application/json`.
"""

import base64
import json
import logging
import mimetypes
import os
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from backend.core.module_config import config_text, module_value
from backend.core.settings import GEMINI_KEY_ENV
from mcp_servers.business import usage

VISION_MODEL_ENV = "AUTOPILOT_VISION_MODEL"
"""Env var with the Gemini model for documents and images (set in the MCP registry)."""

DEFAULT_VISION_MODEL = module_value("vision", "default_vision_model")
"""Model used when the registry does not set AUTOPILOT_VISION_MODEL."""

logger = logging.getLogger("autopilot.mcp.documents.vision")

GEMINI_URL = module_value("vision", "gemini_url")
"""Gemini generateContent endpoint."""

MAX_INLINE_BYTES = module_value("vision", "max_inline_bytes")
"""Largest file sent inline to Gemini."""

HTTP_TIMEOUT_SECONDS = module_value("vision", "http_timeout_seconds")
"""Timeout of one Gemini call."""

INLINE_MIME_PREFIXES = tuple(module_value("vision", "inline_mime_prefixes"))
"""File types Gemini reads inline."""

GEMINI_SERVICE = module_value("vision", "service_name")
"""Service (and provider) name stored in the processing statistics for Gemini calls."""

CONTRACT_PROMPT = config_text("prompts/shared/vision_contract.md")
"""Instruction for general contract extraction."""


def _model() -> str:
    """Return the Gemini model used for documents."""
    return os.getenv(VISION_MODEL_ENV, "").strip() or DEFAULT_VISION_MODEL


def available() -> bool:
    """True when a Gemini key is configured."""
    return bool(os.getenv(GEMINI_KEY_ENV, "").strip())


def _inline_part(path: Path) -> dict[str, Any]:
    """Return the inline_data part of a file (raises ToolError when unsupported or too big)."""
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if not mime.startswith(INLINE_MIME_PREFIXES):
        raise ToolError(f"Gemini no puede leer {path.suffix} directamente.")
    try:
        data = path.read_bytes()
    except OSError as exc:
        logger.error("Cannot read %s for Gemini: %s", path, exc)
        raise ToolError(f"No pude leer {path.name}: {exc}") from exc
    if len(data) > MAX_INLINE_BYTES:
        raise ToolError(f"{path.name} es demasiado grande para analizarlo ({len(data) // (1024 * 1024)} MB).")
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}}


async def generate(path: Path, prompt: str, as_json: bool = False, step: str = "generate") -> str:
    """Send one file plus a prompt to Gemini and return the text answer.

    Records the call as `step` (tokens from `usageMetadata`, duration, or the error) in the current usage collector."""
    key = os.getenv(GEMINI_KEY_ENV, "").strip()
    if not key:
        raise ToolError("Falta GEMINI-API-KEY para analizar documentos e imágenes.")
    body: dict[str, Any] = {"contents": [{"role": "user", "parts": [_inline_part(path), {"text": prompt}]}]}
    if as_json:
        body["generationConfig"] = {"responseMimeType": "application/json"}
    model, start = _model(), usage.started()
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(GEMINI_URL.format(model=model), json=body, headers={"x-goog-api-key": key})
    except httpx.HTTPError as exc:
        error = type(exc).__name__
        logger.warning("Gemini transport failed during %s with model %s (%s)", step, model, error)
        usage.record(step, GEMINI_SERVICE, start, provider=GEMINI_SERVICE, model=model, error=error)
        raise ToolError(f"Gemini request failed during {step} ({error}).") from exc
    if response.status_code >= 400:
        logger.error("Gemini HTTP %s: %s", response.status_code, response.text[:300])
        usage.record(step, GEMINI_SERVICE, start, provider=GEMINI_SERVICE, model=model, error=f"HTTP {response.status_code}")
        raise ToolError(f"Gemini respondió {response.status_code}.")
    data = response.json()
    meta = data.get("usageMetadata") or {}
    outputs = (meta.get("candidatesTokenCount") or 0) + (meta.get("thoughtsTokenCount") or 0) if meta else None
    usage.record(step, GEMINI_SERVICE, start, provider=GEMINI_SERVICE, model=model, input_tokens=meta.get("promptTokenCount"),
                 output_tokens=outputs, total_tokens=meta.get("totalTokenCount"))
    candidates = data.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    return "".join(part.get("text", "") for part in parts).strip()


async def generate_json(path: Path, prompt: str, step: str = "generate") -> dict[str, Any]:
    """Like `generate`, parsing a JSON object answer (empty dict when unparseable)."""
    text = await generate(path, prompt, as_json=True, step=step)
    try:
        value = json.loads(text.strip().removeprefix("```json").removesuffix("```"))
    except ValueError:
        logger.warning("Gemini returned non-JSON for %s", path.name)
        return {}
    return value if isinstance(value, dict) else {}


async def classify(path: Path, labels: dict[str, str]) -> str:
    """Return the label (key of `labels`) that best describes the file."""
    options = "\n".join(f"- {key}: {description}" for key, description in labels.items())
    answer = await generate_json(path, f"Clasifica el archivo adjunto en UNA de estas categorías:\n{options}\nResponde JSON {{\"tipo\": \"<clave>\"}}.",
                                 step="classify")
    label = str(answer.get("tipo", "")).strip()
    return label if label in labels else "otro"


async def extract_contract(path: Path) -> dict[str, Any]:
    """Extract the key terms of any contract with Gemini."""
    return await generate_json(path, CONTRACT_PROMPT, step="contract")
