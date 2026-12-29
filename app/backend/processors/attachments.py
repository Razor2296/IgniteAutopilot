"""Composer attachments: files and folders the user hands to Autopilot.

Attaching is consent. Every attached path is added to a grants file that the MCP servers
read on each call (`mcp_servers.shared.common.workspace_roots`), so the agent can work on
it even outside the configured workspace roots, without restarting the servers. Pasted or
dropped bytes without a disk path (screenshots, images from a browser) are saved under
`<data>/uploads`, which is always readable.
"""

import base64
import binascii
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.runtime import data_dir

logger = get_logger("attachments")

UPLOADS_DIR_NAME = module_value("attachments", "uploads_dir_name")
"""Folder in the data dir that keeps pasted and dropped bytes."""

GRANTS_FILE_NAME = module_value("attachments", "grants_file_name")
"""File in the data dir listing the attached paths the MCP servers may use."""

MAX_UPLOAD_BYTES = module_value("attachments", "max_upload_bytes")
"""Largest pasted or dropped file stored in uploads."""

MAX_GRANTS = module_value("attachments", "max_grants")
"""Attached paths kept; the oldest are forgotten first."""

MAX_NAME_CHARS = module_value("attachments", "max_name_chars")
"""Longest file name kept for an upload."""

UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
"""Characters Windows does not allow in a file name."""


class AttachmentError(ValueError):
    """An attachment that cannot be used; the message is safe to show to the user."""


def uploads_dir() -> Path:
    """Return the uploads folder, creating it when missing.

    Raises:
        OSError: the folder cannot be created.
    """
    folder = data_dir() / UPLOADS_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def grants_path() -> Path:
    """Return the path of the grants file."""
    return data_dir() / GRANTS_FILE_NAME


def load_grants() -> list[str]:
    """Return the attached paths granted so far ([] when none or unreadable)."""
    path = grants_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Attachment grants unreadable (%s); ignoring them", exc)
        return []
    return [str(item) for item in data if isinstance(item, str)] if isinstance(data, list) else []


def granted_roots() -> list[Path]:
    """Return the uploads folder and every attached path, for the MCP servers' confinement."""
    try:
        roots = [uploads_dir().resolve()]
    except OSError as exc:
        logger.warning("Uploads folder unavailable: %s", exc)
        roots = []
    return roots + [Path(item) for item in load_grants()]


def describe(path: Path) -> dict[str, Any]:
    """Return the attachment record (path, name, kind, size) of an existing path."""
    is_folder = path.is_dir()
    try:
        size = 0 if is_folder else path.stat().st_size
    except OSError as exc:
        logger.warning("Cannot stat %s: %s", path, exc)
        size = 0
    return {"path": str(path), "name": path.name or str(path), "kind": "folder" if is_folder else "file", "size": size}


def _save_grants(paths: list[str]) -> None:
    """Write the grants file atomically.

    Raises:
        AttachmentError: the file could not be written.
    """
    target = grants_path()
    temp = target.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(paths, ensure_ascii=False, indent=1), encoding="utf-8")
        temp.replace(target)
    except OSError as exc:
        logger.error("Attachment grants not saved: %s", exc)
        raise AttachmentError(tr("attach_not_saved")) from exc


def grant(raw_paths: list[str]) -> list[dict[str, Any]]:
    """Grant the MCP servers access to existing files or folders and return their records.

    Raises:
        AttachmentError: a path does not exist, is a whole drive, or the grant cannot be saved.
    """
    resolved: list[Path] = []
    for raw in raw_paths:
        try:
            path = Path(str(raw).strip()).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            logger.warning("Invalid attachment path %r: %s", raw, exc)
            raise AttachmentError(tr("attach_invalid", path=raw)) from exc
        if not path.exists():
            raise AttachmentError(tr("attach_missing", path=path))
        if path == Path(path.anchor):
            raise AttachmentError(tr("attach_drive", path=path))
        resolved.append(path)
    new = [str(path) for path in resolved]
    kept = [item for item in load_grants() if item not in new] + new
    _save_grants(kept[-MAX_GRANTS:])
    logger.info("Attached %d path(s); %d granted in total", len(new), min(len(kept), MAX_GRANTS))
    return [describe(path) for path in resolved]


def safe_name(name: str) -> str:
    """Return a Windows-safe file name for an upload."""
    base = UNSAFE_NAME_CHARS.sub("_", Path(str(name or "")).name).strip(" .")
    return base[-MAX_NAME_CHARS:] or "archivo"


def decode_upload(name: str, data_base64: str) -> bytes:
    """Validate and decode an uploaded file.

    Raises:
        AttachmentError: the data is not base64 or is too large.
    """
    payload = data_base64.split(",", 1)[1] if data_base64.startswith("data:") else data_base64
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        logger.warning("Upload %r is not valid base64: %s", name, exc)
        raise AttachmentError(tr("attach_damaged")) from exc
    if len(data) > MAX_UPLOAD_BYTES:
        raise AttachmentError(tr("attach_too_big", mb=MAX_UPLOAD_BYTES // (1024 * 1024)))
    return data


def save_upload(name: str, data_base64: str) -> dict[str, Any]:
    """Store uploaded bytes locally and return the attachment record.

    Raises:
        AttachmentError: the data is invalid, too large, or cannot be written.
    """
    return save_upload_bytes(name, decode_upload(name, data_base64))


def save_upload_bytes(name: str, data: bytes) -> dict[str, Any]:
    """Save bounded upload bytes under the date-based uploads directory.

    Raises:
        AttachmentError: the data is too large or cannot be written.
    """
    if len(data) > MAX_UPLOAD_BYTES:
        raise AttachmentError(tr("attach_too_big", mb=MAX_UPLOAD_BYTES // (1024 * 1024)))
    now = datetime.now()
    try:
        folder = uploads_dir() / now.strftime("%Y%m%d")
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{now.strftime('%H%M%S_%f')}_{safe_name(name)}"
        target.write_bytes(data)
    except OSError as exc:
        logger.error("Upload %r not saved: %s", name, exc)
        raise AttachmentError(tr("attach_upload_failed")) from exc
    logger.info("Upload saved: %s (%d bytes)", target.name, len(data))
    return describe(target)


def attachment_note(attachments: list[Any]) -> str:
    """Return the text appended to the user's message so the model knows what was attached (English, like the prompt)."""
    if not attachments:
        return ""
    lines = []
    for item in attachments:
        record = item if isinstance(item, dict) else item.model_dump()
        kind = "folder" if record.get("kind") == "folder" else "file"
        lines.append(f"- {record.get('path', '')} ({kind})")
    return (
        "\n\n[User attachments: local paths you can already open with your tools "
        "(workspace, office, documents, vision). Review them to answer.]\n" + "\n".join(lines)
    )
