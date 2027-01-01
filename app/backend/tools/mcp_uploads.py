"""Stage MCP attachments in the private Blob container for a later agent run."""

import base64
import binascii
import hashlib
import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

from azure.core.exceptions import AzureError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import ContainerClient

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.settings import get_settings
from backend.processors.attachments import MAX_UPLOAD_BYTES, AttachmentError, decode_upload, safe_name, save_upload_bytes, uploads_dir

logger = get_logger("mcp_uploads")

MCP_UPLOAD_CONTAINER_ENV = "AUTOPILOT_MCP_UPLOAD_CONTAINER"
"""Private Blob container reserved for explicit MCP uploads."""


UPLOAD_RESERVE_BYTES = module_value("attachments", "upload_reserve_bytes")
"""Minimum local space left for reports and task history after staging an upload batch."""


def _storage() -> tuple[DefaultAzureCredential, ContainerClient]:
    """Open the configured staging container without accepting client-supplied URLs.

    Raises:
        AttachmentError: Blob staging is unavailable or points at the operational container.
    """
    settings = get_settings()
    name = os.getenv(MCP_UPLOAD_CONTAINER_ENV, "").strip()
    if not name or not settings.blob_account_url or name == settings.blob_raw_container:
        raise AttachmentError("A separate MCP upload container is not configured.")
    credential = DefaultAzureCredential()
    return credential, ContainerClient(settings.blob_account_url, name, credential=credential)


def proposal_artifact(path: Path) -> dict[str, str]:
    """Keep a checksum and, on hosted nodes, a private recovery copy outside the attachment namespace."""
    try:
        data = path.read_bytes()
        artifact = {"sha256": hashlib.sha256(data).hexdigest()}
        if os.getenv(MCP_UPLOAD_CONTAINER_ENV):
            key = str(uuid4())
            credential, storage = _storage()
            with credential, storage:
                storage.get_blob_client(f"proposals/{key}").upload_blob(data, overwrite=False)
            artifact["key"] = key
        return artifact
    except (OSError, AzureError) as exc:
        raise AttachmentError("Cannot preserve the test workbook.") from exc


def verify_proposal(path: Path, artifact: dict[str, str]) -> None:
    """Restore a missing workbook from its private copy. Never replace an existing file."""
    try:
        if path.is_file():
            data = path.read_bytes()
        elif artifact.get("key"):
            key = UUID(artifact["key"])
            credential, storage = _storage()
            with credential, storage:
                data = storage.get_blob_client(f"proposals/{key}").download_blob().readall()
            if hashlib.sha256(data).hexdigest() != artifact.get("sha256"):
                raise AttachmentError("Unexpected workbook content.")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as target:
                target.write(data)
        else:
            raise AttachmentError("The original workbook is unavailable.")
        if artifact.get("sha256") and hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise AttachmentError("The workbook has changed.")
    except (OSError, AzureError, ValueError) as exc:
        raise AttachmentError("Cannot verify the test workbook.") from exc


def stage_upload(name: str, data_base64: str) -> dict:
    """Save a validated attachment under a new opaque staging ID.

    Raises:
        AttachmentError: the upload could not be validated or stored.
    """
    name = safe_name(name)
    data = decode_upload(name, data_base64)
    upload_id = str(uuid4())
    credential, storage = _storage()
    try:
        with credential, storage:
            storage.get_blob_client(upload_id).upload_blob(
                data, overwrite=False, metadata={"filename": base64.b64encode(name.encode()).decode("ascii")},
            )
    except AzureError as exc:
        logger.warning("MCP upload %s failed (%s)", upload_id, type(exc).__name__)
        raise AttachmentError("The file could not be saved in MCP staging.") from exc
    return {"upload_id": upload_id, "name": name, "size": len(data)}


def materialize_uploads(upload_ids: list[str]) -> list[dict]:
    """Copy explicitly referenced staged files to the engine's allowed uploads folder.

    Raises:
        AttachmentError: any reference is malformed, unreadable, or exceeds the upload limit.
    """
    try:
        keys = list(dict.fromkeys(str(UUID(value)) for value in upload_ids))
    except ValueError as exc:
        raise AttachmentError("Invalid MCP upload ID.") from exc
    if not keys:
        return []
    credential, storage = _storage()
    attachments = []
    try:
        with credential, storage:
            batch = []
            total = 0
            for key in keys:
                blob = storage.get_blob_client(key)
                properties = blob.get_blob_properties()
                if properties.size > MAX_UPLOAD_BYTES:
                    raise AttachmentError("The staged file exceeds the upload limit.")
                name = base64.b64decode(properties.metadata["filename"], validate=True).decode()
                total += properties.size
                batch.append((blob, name, properties.size))
            if total + UPLOAD_RESERVE_BYTES > shutil.disk_usage(uploads_dir()).free:
                raise AttachmentError("Insufficient local storage for the staged files.")
            for blob, name, expected in batch:
                data = blob.download_blob(offset=0, length=expected + 1).readall()
                if len(data) != expected:
                    raise AttachmentError("A staged file changed while being retrieved.")
                attachments.append(save_upload_bytes(name, data))
    except (AzureError, OSError, KeyError, UnicodeError, binascii.Error) as exc:
        logger.warning("MCP staged attachment could not be read (%s)", type(exc).__name__)
        raise AttachmentError("A staged file could not be retrieved.") from exc
    return attachments
