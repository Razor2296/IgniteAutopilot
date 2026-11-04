"""Per-user encrypted JSON files with Windows DPAPI (CryptProtectData), for OAuth tokens."""

import ctypes
import json
import logging
from ctypes import wintypes
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ENTROPY = b"ignite-autopilot-token-store-v1"
"""Extra DPAPI entropy so other apps of the same user cannot decrypt the files blindly."""


class _Blob(ctypes.Structure):
    """DATA_BLOB used by the DPAPI calls."""

    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
    """Wrap bytes in a DATA_BLOB (the buffer is returned to keep it alive)."""
    buffer = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _from_blob(blob: _Blob) -> bytes:
    """Copy a DATA_BLOB returned by DPAPI and free it.

    Raises:
        OSError: the Windows API failed.
    """
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob.pbData)


def protect(data: bytes) -> bytes:
    """Encrypt bytes for the current Windows user.

    Raises:
        OSError: CryptProtectData failed.
    """
    source, _keep = _to_blob(data)
    entropy, _keep_entropy = _to_blob(ENTROPY)
    output = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0, ctypes.byref(output)):
        raise OSError(ctypes.GetLastError(), "CryptProtectData failed")
    return _from_blob(output)


def unprotect(data: bytes) -> bytes:
    """Decrypt bytes encrypted by `protect` for the current Windows user.

    Raises:
        OSError: CryptUnprotectData failed (other user, other machine or corrupt data).
    """
    source, _keep = _to_blob(data)
    entropy, _keep_entropy = _to_blob(ENTROPY)
    output = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0, ctypes.byref(output)):
        raise OSError(ctypes.GetLastError(), "CryptUnprotectData failed")
    return _from_blob(output)


def save_json(path: Path, value: dict[str, Any]) -> None:
    """Encrypt and write a JSON document.

    Raises:
        OSError: the file could not be written or DPAPI failed.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(protect(json.dumps(value).encode("utf-8")))
    except OSError as exc:
        logger.error("Encrypted store %s not saved: %s", path.name, exc)
        raise


def load_json(path: Path) -> dict[str, Any] | None:
    """Read and decrypt a JSON document (None when missing or unreadable)."""
    if not path.is_file():
        return None
    try:
        return json.loads(unprotect(path.read_bytes()).decode("utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Encrypted store %s unreadable: %s", path.name, exc)
        return None
