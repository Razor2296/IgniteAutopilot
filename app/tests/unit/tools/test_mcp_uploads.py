"""Verify MCP staging round trips through Blob Storage without live credentials."""

import base64
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from backend.processors.attachments import AttachmentError
from backend.tools import mcp_uploads

logger = logging.getLogger(__name__)


def test_staged_file_round_trip(monkeypatch, tmp_path):
    """Store exact bytes under an opaque ID and materialize the original file once."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    credential, storage = MagicMock(), MagicMock()
    monkeypatch.setattr(mcp_uploads, "_storage", lambda: (credential, storage))
    blob = storage.get_blob_client.return_value
    original = b"synthetic invoice bytes"
    staged = mcp_uploads.stage_upload("invoice.pdf", base64.b64encode(original).decode())
    assert storage.get_blob_client.call_args.args == (staged["upload_id"],)
    assert blob.upload_blob.call_args.args == (original,)
    assert blob.upload_blob.call_args.kwargs["overwrite"] is False
    blob.get_blob_properties.return_value = SimpleNamespace(size=len(original), metadata=blob.upload_blob.call_args.kwargs["metadata"])
    blob.download_blob.return_value.readall.return_value = original

    attachments = mcp_uploads.materialize_uploads([staged["upload_id"], staged["upload_id"]])

    assert len(attachments) == 1
    assert next(tmp_path.rglob("*_invoice.pdf")).read_bytes() == original


def test_recover_private_proposal_after_restart(monkeypatch, tmp_path):
    """A new replica must recover only the exact workbook bound to the proposal."""
    monkeypatch.setenv(mcp_uploads.MCP_UPLOAD_CONTAINER_ENV, "private")
    credential, storage = MagicMock(), MagicMock()
    monkeypatch.setattr(mcp_uploads, "_storage", lambda: (credential, storage))
    original = tmp_path / "original.xlsx"
    original.write_bytes(b"approved content")
    artifact = mcp_uploads.proposal_artifact(original)
    assert storage.get_blob_client.call_args.args == ("proposals/" + artifact["key"],)
    blob = storage.get_blob_client.return_value
    restored = tmp_path / "replica" / "report.xlsx"
    blob.download_blob.return_value.readall.return_value = b"different content"
    with pytest.raises(AttachmentError):
        mcp_uploads.verify_proposal(restored, artifact)
    assert not restored.exists()
    blob.download_blob.return_value.readall.return_value = original.read_bytes()
    mcp_uploads.verify_proposal(restored, artifact)
    assert restored.read_bytes() == original.read_bytes()


def test_upload_id_cannot_point_outside_staging():
    """Reject a URL or path before accessing Blob Storage."""
    with pytest.raises(AttachmentError, match="Invalid MCP upload ID"):
        mcp_uploads.materialize_uploads(["https://example.invalid/raw-documents/invoice.pdf"])


def test_preflight_counts_all_unique_uploads_before_download(monkeypatch):
    """Reject a batch that would consume the configured reserve before writing any files."""
    storage = MagicMock()
    monkeypatch.setattr(mcp_uploads, "_storage", lambda: (MagicMock(), storage))
    blob = storage.get_blob_client.return_value
    blob.get_blob_properties.return_value = SimpleNamespace(size=5, metadata={"filename": "YS50eHQ="})
    monkeypatch.setattr(mcp_uploads.shutil, "disk_usage", lambda _: SimpleNamespace(free=mcp_uploads.UPLOAD_RESERVE_BYTES + 8))
    first, second = str(uuid4()), str(uuid4())
    with pytest.raises(AttachmentError, match="Insufficient"):
        mcp_uploads.materialize_uploads([first, first, second])
    assert blob.get_blob_properties.call_count == 2
    blob.download_blob.assert_not_called()


def test_staged_file_size_change_fails_before_use(monkeypatch):
    """A changed staged file cannot silently become a truncated attachment."""
    storage = MagicMock()
    monkeypatch.setattr(mcp_uploads, "_storage", lambda: (MagicMock(), storage))
    blob = storage.get_blob_client.return_value
    blob.get_blob_properties.return_value = SimpleNamespace(size=5, metadata={"filename": "YS50eHQ="})
    blob.download_blob.return_value.readall.return_value = b"longer"
    with pytest.raises(AttachmentError, match="changed"):
        mcp_uploads.materialize_uploads([str(uuid4())])
    assert not list(mcp_uploads.uploads_dir().iterdir())
