"""Composer attachments: grants (consent), uploads, MCP confinement, engine routes and the agent message."""

import base64
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.core.schemas import Attachment, RunRequest
from backend.processors import attachments
from backend.processors.agent import AgentRunner
from backend.processors.brains import BrainReply
from backend.processors.runs import Run, RunStore, ThreadStore
from mcp_servers.shared.common import AccessDenied, confine, workspace_roots
from server import main as server

logger = logging.getLogger(__name__)

TOKEN = "t" * 43
"""Engine token used by the route tests."""


@pytest.fixture
def outside(tmp_path):
    """A file and a folder outside every configured workspace root."""
    folder = tmp_path / "Escritorio" / "Facturas"
    folder.mkdir(parents=True)
    file = tmp_path / "Escritorio" / "contrato.pdf"
    file.write_bytes(b"%PDF-1.4 demo")
    return file, folder


def test_grant_describes_files_and_folders(outside):
    """Granting returns chip records (kind, name, size) and persists the resolved paths."""
    file, folder = outside
    records = attachments.grant([str(file), str(folder)])
    assert records[0] == {"path": str(file.resolve()), "name": "contrato.pdf", "kind": "file", "size": 13}
    assert records[1]["kind"] == "folder" and records[1]["size"] == 0
    assert attachments.load_grants() == [str(file.resolve()), str(folder.resolve())]


def test_grant_rejects_missing_paths_and_whole_drives(tmp_path, outside):
    """A missing path or a drive root is refused with a user-safe message."""
    with pytest.raises(attachments.AttachmentError, match="No existe"):
        attachments.grant([str(tmp_path / "nope.txt")])
    with pytest.raises(attachments.AttachmentError, match="unidad completa"):
        attachments.grant([outside[0].anchor])


def test_grants_dedupe_and_keep_the_newest(outside, monkeypatch):
    """Re-attaching moves a path to the end; the list is capped, oldest first out."""
    file, folder = outside
    monkeypatch.setattr(attachments, "MAX_GRANTS", 2)
    attachments.grant([str(file)])
    attachments.grant([str(folder)])
    attachments.grant([str(file)])
    assert attachments.load_grants() == [str(folder.resolve()), str(file.resolve())]
    extra = folder / "nota.txt"
    extra.write_text("x", encoding="utf-8")
    attachments.grant([str(extra)])
    assert attachments.load_grants() == [str(file.resolve()), str(extra.resolve())]


def test_corrupt_grants_file_is_ignored():
    """A broken grants file never breaks the MCP servers."""
    attachments.grants_path().write_text("{not json", encoding="utf-8")
    assert attachments.load_grants() == []


def test_save_upload_stores_bytes_with_a_safe_name():
    """Pasted bytes land in uploads (data: prefix accepted) under a Windows-safe name."""
    data = "data:image/png;base64," + base64.b64encode(b"\x89PNG demo").decode()
    record = attachments.save_upload('cap:tura<1>.png', data)
    saved = Path(record["path"])
    assert record["kind"] == "file" and record["size"] == 9 and record["name"].endswith("cap_tura_1_.png")
    assert attachments.uploads_dir().resolve() in saved.resolve().parents and saved.read_bytes() == b"\x89PNG demo"


def test_save_upload_rejects_bad_or_huge_data(monkeypatch):
    """Invalid base64 and oversized files are refused before touching disk."""
    with pytest.raises(attachments.AttachmentError, match="dañado"):
        attachments.save_upload("x.png", "%%%not-base64%%%")
    monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", 4)
    with pytest.raises(attachments.AttachmentError, match="supera"):
        attachments.save_upload("x.bin", base64.b64encode(b"12345").decode())


def test_attached_paths_become_reachable_for_mcp_tools(outside, monkeypatch, tmp_path):
    """Before attaching, the file is outside the roots; after, confine() allows it and its folder's children."""
    file, folder = outside
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(tmp_path / "Documents"))
    with pytest.raises(AccessDenied):
        confine(str(file))
    attachments.grant([str(file), str(folder)])
    assert confine(str(file)) == file.resolve()
    assert confine(str(folder / "enero.xlsx")) == (folder / "enero.xlsx").resolve()
    assert attachments.uploads_dir().resolve() in workspace_roots()
    with pytest.raises(AccessDenied):
        confine(str(file.parent / "otro.txt"))


def test_attachment_note_lists_paths_and_kinds():
    """The model gets every path with its kind; no attachments means no note."""
    assert attachments.attachment_note([]) == ""
    note = attachments.attachment_note([
        Attachment(path="C:/x/a.pdf", name="a.pdf"), {"path": "C:/x/Fotos", "kind": "folder"},
    ])
    assert "- C:/x/a.pdf (file)" in note and "- C:/x/Fotos (folder)" in note


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with the real routes but no lifespan (no MCP servers, no watchers)."""

    @asynccontextmanager
    async def no_lifespan(_app):
        """Skip engine startup."""
        yield

    monkeypatch.setattr(server.app.router, "lifespan_context", no_lifespan)
    monkeypatch.setattr(server.engine, "token", TOKEN)
    monkeypatch.setattr(server.engine, "runs", RunStore(), raising=False)
    monkeypatch.setattr(server.engine, "threads", ThreadStore(tmp_path / "threads"), raising=False)
    with TestClient(server.app) as test_client:
        yield test_client


def test_attach_and_upload_routes(client, outside):
    """/api/attachments grants paths, /api/uploads stores bytes; errors come back as 422 with a readable detail."""
    headers = {"X-Autopilot-Token": TOKEN}
    response = client.post("/api/attachments", json={"paths": [str(outside[0])]}, headers=headers)
    assert response.status_code == 200 and response.json()["attachments"][0]["name"] == "contrato.pdf"
    missing = client.post("/api/attachments", json={"paths": [str(outside[1] / "nada.txt")]}, headers=headers)
    assert missing.status_code == 422 and "No existe" in missing.json()["detail"]
    upload = client.post("/api/uploads", json={"name": "captura.png", "data_base64": base64.b64encode(b"img").decode()}, headers=headers)
    assert upload.status_code == 200 and upload.json()["attachment"]["size"] == 3
    assert client.post("/api/uploads", json={"name": "x", "data_base64": "x"}).status_code == 401


class OneShotBrain:
    """Brain double that answers once and records the messages it saw."""

    def __init__(self) -> None:
        """Start with no recorded requests."""
        self.messages: list = []

    async def step(self, model, system, tools, messages, max_tokens):
        """Record the history and end the turn."""
        self.messages = json.loads(json.dumps(messages))
        return BrainReply([{"type": "text", "text": "Listo."}], "end_turn")


class NoTools:
    """MCP host double without tools."""

    def claude_tools(self) -> list[dict]:
        """No tools."""
        return []


@pytest.mark.asyncio
async def test_agent_sends_paths_to_the_model_and_keeps_chips_in_the_transcript(tmp_path):
    """The model sees the attachment note; the transcript keeps the user's text and the chip records."""
    brain = OneShotBrain()
    runner = AgentRunner(NoTools(), ThreadStore(tmp_path / "threads"), activity=None, memory=None, brain_factory=lambda _p: brain)
    item = Attachment(path="C:/Users/julian/Desktop/contrato.pdf", name="contrato.pdf", size=13)
    await runner.execute(Run("thr_attach01"), RunRequest(text="Resume esto", attachments=[item]))
    sent = brain.messages[0]["content"]
    assert sent.startswith("Resume esto") and "C:/Users/julian/Desktop/contrato.pdf (file)" in sent
    user = runner.threads.load("thr_attach01")["transcript"][0]
    assert user["text"] == "Resume esto" and user["attachments"][0]["name"] == "contrato.pdf"
