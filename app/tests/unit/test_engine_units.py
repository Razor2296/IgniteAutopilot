"""Pure helpers: MCP host utilities, memory chunking, watcher diffs and notifications."""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from engine.mcp_host import build_child_env, qualify, result_to_text
from engine.memory import chunk_text, normalize, to_pgvector
from engine.notifier import render_activity
from engine.schemas import ActivityRecord
from engine.watchers import HealthWatcher, WatchState, diff_snapshots, format_extraction

logger = logging.getLogger(__name__)


def test_qualify_is_claude_safe():
    """Qualified names only use [a-zA-Z0-9_-] and stay within 64 chars."""
    assert qualify("workspace", "read_file") == "workspace__read_file"
    assert qualify("my.server", "do it!") == "my_server__do_it_"
    assert len(qualify("s" * 40, "t" * 40)) == 64


def test_result_to_text_flattens_blocks_and_errors():
    """Text, images and structured content become one string; is_error is kept."""
    blocks = [SimpleNamespace(type="text", text="hola"), SimpleNamespace(type="image", mime_type="image/png")]
    result = SimpleNamespace(content=blocks, is_error=True, structured_content=None)
    assert result_to_text(result) == ("hola\n[image image/png]", True)
    structured = SimpleNamespace(content=[], is_error=False, structured_content={"a": 1})
    assert result_to_text(structured) == ('{"a": 1}', False)


def test_child_env_carries_no_parent_secrets(monkeypatch):
    """Stdio servers only inherit allowlisted vars; secrets need an explicit registry entry."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("PATH", "C:/bin")
    env = build_child_env({"EXTRA": "1"})
    assert "ANTHROPIC_API_KEY" not in env
    assert env["PATH"] == "C:/bin" and env["EXTRA"] == "1"
    assert "AUTOPILOT_WORKSPACE_ROOTS" in env


def test_chunking_overlaps_and_covers_text():
    """Long text splits into overlapping chunks that cover the original."""
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
    chunks = chunk_text(text, size=500, overlap=100)
    assert len(chunks) > 5
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert chunks[0].startswith("line 0") and "line 199" in chunks[-1]
    assert chunk_text("") == [] and chunk_text("corto") == ["corto"]


def test_vector_helpers():
    """Vectors are L2-normalized and formatted as pgvector literals."""
    vector = normalize([3.0, 4.0])
    assert vector == pytest.approx([0.6, 0.8])
    assert to_pgvector([0.5, -1.0]) == "[0.5000000,-1.0000000]"


def test_diff_snapshots_detects_new_and_modified():
    """New paths and newer mtimes are reported; unchanged files are not."""
    before = {"a": 1.0, "b": 1.0}
    after = {"a": 1.0, "b": 2.0, "c": 1.0}
    assert diff_snapshots(before, after) == (["c"], ["b"])


def test_format_extraction_lists_fields():
    """An Ignite API row becomes a readable notification with its fields."""
    row = {
        "id": "x", "file_name": "factura.pdf", "file_type": "application/pdf", "media_type": "document",
        "file_size_bytes": 20480, "template_used": "invoice", "llm_provider": "gemini", "model_used": "flash",
        "duration_seconds": 3.2, "total_tokens": 900,
        "extracted_info": {"fields": {"total": {"value": "120.00"}, "ruc": "20123"}},
    }
    record = format_extraction(row)
    assert record.title == "Ignite API procesó factura.pdf"
    assert "total: 120.00" in record.detail and "ruc: 20123" in record.detail


def test_render_activity_escapes_html():
    """Notification HTML escapes model/tool text."""
    record = ActivityRecord(kind="run", title="<script>x</script>", detail="a & b", at=datetime(2026, 11, 1, tzinfo=timezone.utc))
    subject, plain, html_body = render_activity(record)
    assert subject.startswith("[Ignite Autopilot]")
    assert "<script>" not in html_body and "&lt;script&gt;" in html_body
    assert "a & b" in plain


class _FakeActivity:
    """Collects recorded activity."""

    def __init__(self) -> None:
        """Start empty."""
        self.records: list[ActivityRecord] = []

    async def record(self, record: ActivityRecord, email: bool = True) -> int:
        """Store the record."""
        self.records.append(record)
        return len(self.records)


@pytest.mark.asyncio
async def test_health_alert_has_cooldown(tmp_path, monkeypatch):
    """A disk over the threshold alerts once, then stays quiet within the cooldown."""
    import engine.watchers as watchers

    monkeypatch.setattr(watchers, "health_snapshot", lambda: {"cpu": 10, "memory": 50, "disks": {"C:\\": 99}})
    activity = _FakeActivity()
    watcher = HealthWatcher(activity, WatchState(tmp_path / "state.json"))
    assert await watcher.poll_once() == 1
    assert await watcher.poll_once() == 0
    assert activity.records[0].title.startswith("Disco C:")
