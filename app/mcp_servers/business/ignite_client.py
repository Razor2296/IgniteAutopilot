"""Ignite API client for Autopilot: send a file to `/api/v1/extract` and get normalized rows.

Same contract as Ignite Chat's client: multipart upload with `template_name` and `mode=auto`;
HTTP 200 returns the extraction, HTTP 202 returns a job polled at `/api/v1/jobs/{id}`.
`extracted_info` arrives as {row_1: {Field: {value: ...}}} (or a list of such maps); it is
flattened to a list of {Field: value} dicts.
"""

import asyncio
import logging
import mimetypes
import os
import time
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from backend.core.module_config import module_value
from mcp_servers.business import usage

IGNITE_URL_ENV = "IGNITE_API_URL"
"""Env var with Ignite API's base URL (set in the MCP registry)."""

IGNITE_KEY_ENV = "IGNITE_API_KEY"
"""Env var with Ignite API's key (secret, set by the host from Key Vault)."""

logger = logging.getLogger("autopilot.mcp.documents.ignite")

POLL_INTERVAL_SECONDS = module_value("ignite_client", "poll_interval_seconds")
"""Pause between job status polls."""

MAX_WAIT_SECONDS = module_value("ignite_client", "max_wait_seconds")
"""Budget for one extraction (below the engine's 300 s tool timeout)."""

CONNECT_TIMEOUT_SECONDS = module_value("ignite_client", "connect_timeout_seconds")
"""Connect timeout (Container Apps may cold-start)."""

MAX_UPLOAD_BYTES = module_value("ignite_client", "max_upload_bytes")
"""Largest file sent to Ignite API."""

IGNITE_SERVICE = module_value("ignite_client", "service_name")
"""Service name stored in the processing statistics for Ignite API calls."""


def _config() -> tuple[str, str]:
    """Return (base URL, API key) or raise a user-safe ToolError."""
    url = os.getenv(IGNITE_URL_ENV, "").strip().rstrip("/")
    key = os.getenv(IGNITE_KEY_ENV, "").strip()
    if not url or not key:
        raise ToolError("Ignite API no está configurado: falta IGNITE_API_URL o IGNITE-API-KEY en el Key Vault.")
    return url, key


def field_value(value: Any) -> Any:
    """Return the plain value of an extracted field ({value: x, confidence: ...} → x)."""
    if isinstance(value, dict):
        return value.get("value", value.get("valor", ""))
    return value


def normalize_rows(extracted_info: Any) -> list[dict[str, Any]]:
    """Flatten Ignite API `extracted_info` into a list of {field: value} rows (row order kept)."""
    if isinstance(extracted_info, list):
        rows: list[dict[str, Any]] = []
        for item in extracted_info:
            rows.extend(normalize_rows(item))
        return rows
    if not isinstance(extracted_info, dict) or not extracted_info:
        return []
    if all(str(key).lower().startswith("row") and isinstance(value, dict) for key, value in extracted_info.items()):
        def order(key: str) -> int:
            """Numeric order of 'row_12'."""
            digits = "".join(ch for ch in key if ch.isdigit())
            return int(digits) if digits else 0

        return [{name: field_value(v) for name, v in extracted_info[key].items()} for key in sorted(extracted_info, key=order)]
    if "fields" in extracted_info and isinstance(extracted_info["fields"], dict):
        return [{name: field_value(v) for name, v in extracted_info["fields"].items()}]
    return [{name: field_value(v) for name, v in extracted_info.items()}]


async def _poll(client: httpx.AsyncClient, url: str, key: str, job_id: str, deadline: float) -> dict[str, Any]:
    """Poll an async extraction job until it completes, fails or the budget runs out."""
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        try:
            response = await client.get(f"{url}/api/v1/jobs/{job_id}", headers={"X-API-Key": key})
        except httpx.HTTPError as exc:
            logger.warning("Polling job %s failed: %s", job_id, exc)
            continue
        if response.status_code not in (200, 202):
            logger.warning("Job %s poll HTTP %s", job_id, response.status_code)
            continue
        body = response.json()
        status = str(body.get("status") or body.get("runtimeStatus") or "").lower()
        if status in ("completed", "success"):
            return body.get("result") if isinstance(body.get("result"), dict) else body
        if status in ("failed", "canceled", "cancelled", "terminated"):
            raise ToolError(f"Ignite API no pudo procesar el archivo: {body.get('error') or body.get('message') or status}")
    raise ToolError("Ignite API tardó demasiado; vuelve a intentarlo (el archivo puede ser muy grande).")


async def extract(path: Path, template: str) -> dict[str, Any]:
    """Extract one file with an Ignite API template; returns the raw response (with `extracted_info`).

    Records the call (tokens, duration, model reported in `metadata`, or the error) in the current usage collector."""
    start = usage.started()
    try:
        response = await _extract(path, template)
    except ToolError as exc:
        usage.record("extract", IGNITE_SERVICE, start, error=str(exc))
        raise
    meta = response.get("metadata") if isinstance(response.get("metadata"), dict) else {}
    tokens = meta.get("tokens_consumed") if isinstance(meta.get("tokens_consumed"), dict) else {}
    usage.record("extract", IGNITE_SERVICE, start, provider=str(meta.get("llm_provider") or ""), model=str(meta.get("model_used") or ""),
                 input_tokens=tokens.get("prompt_tokens"), output_tokens=tokens.get("completion_tokens"),
                 total_tokens=tokens.get("total_tokens"), service_seconds=meta.get("duration_seconds"))
    return response


async def _extract(path: Path, template: str) -> dict[str, Any]:
    """Upload one file to /api/v1/extract and wait for the result (sync 200 or async 202 + polling).

    Raises:
        ToolError: unreadable/empty/too large file, rejected key, HTTP error, timeout or a failed job.
    """
    url, key = _config()
    try:
        data = path.read_bytes()
    except OSError as exc:
        logger.error("Cannot read %s for Ignite API: %s", path, exc)
        raise ToolError(f"No pude leer {path.name}: {exc}") from exc
    if not data:
        raise ToolError(f"{path.name} está vacío.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ToolError(f"{path.name} pesa más de {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    timeout = httpx.Timeout(connect=CONNECT_TIMEOUT_SECONDS, read=MAX_WAIT_SECONDS, write=60, pool=CONNECT_TIMEOUT_SECONDS)
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    logger.info("Ignite API extract %s (%d bytes) template=%s", path.name, len(data), template)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{url}/api/v1/extract", headers={"X-API-Key": key}, params={"mode": "auto"},
                data={"template_name": template}, files={"file": (path.name, data, mime)},
            )
            if response.status_code == 200:
                return response.json()
            if response.status_code == 202:
                info = response.json()
                job_id = info.get("job_id") or info.get("id") or str(info.get("statusQueryGetUri") or "").rstrip("/").split("/")[-1]
                if not job_id:
                    raise ToolError("Ignite API aceptó el archivo pero no devolvió el id del trabajo.")
                return await _poll(client, url, key, str(job_id), deadline)
            if response.status_code in (401, 403):
                raise ToolError("Ignite API rechazó la clave (IGNITE-API-KEY).")
            logger.error("Ignite API HTTP %s: %s", response.status_code, response.text[:300])
            raise ToolError(f"Ignite API respondió {response.status_code}.")
    except httpx.TimeoutException as exc:
        raise ToolError("Ignite API no respondió a tiempo.") from exc
    except httpx.HTTPError as exc:
        raise ToolError(f"No pude contactar Ignite API: {exc}") from exc
