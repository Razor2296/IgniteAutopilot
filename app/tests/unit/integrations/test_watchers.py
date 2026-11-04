"""Watchers: folder snapshot diffs, Ignite API extraction notices and health alert cooldown."""

import logging

import pytest

from backend.core.schemas import ActivityRecord, Risk
from backend.integrations import watchers
from backend.integrations.watchers import HealthWatcher, WatchState, diff_snapshots, format_extraction

logger = logging.getLogger(__name__)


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


class _FakeActivity:
    """Collects recorded activity."""

    def __init__(self) -> None:
        """Start empty."""
        self.records: list[ActivityRecord] = []

    async def record(self, record: ActivityRecord, email: bool = True) -> int:
        """Store the record."""
        self.records.append(record)
        return len(self.records)


class _FakeHost:
    """MCP host stand-in with one tool of a given risk and output."""

    def __init__(self, risk: Risk, text: str, servers: dict | None = None) -> None:
        """Configure the single tool."""
        self.risk = risk
        self.text = text
        self.calls = 0
        self.registry = {"servers": servers or {}}

    def tool(self, name):
        """Return a ToolInfo-like object for any name."""
        return type("T", (), {"risk": self.risk})()

    async def call(self, name, arguments):
        """Return the configured output."""
        self.calls += 1
        return self.text, False


@pytest.mark.asyncio
async def test_mcp_watch_reports_non_empty_output():
    """A read-only tool's text becomes one activity; empty output reports nothing."""
    activity = _FakeActivity()
    watch = watchers.MCPToolWatch(activity, _FakeHost(Risk.READ, "Oferta: Game -50%"), "steam", {"tool": "wishlist_deals", "title": "Ofertas"})
    assert await watch.poll_once() == 1 and activity.records[0].title == "Ofertas"
    quiet = watchers.MCPToolWatch(activity, _FakeHost(Risk.READ, ""), "steam", {"tool": "wishlist_deals"})
    assert await quiet.poll_once() == 0
    no_content = watchers.MCPToolWatch(activity, _FakeHost(Risk.READ, watchers.NO_OUTPUT), "steam", {"tool": "wishlist_deals"})
    assert await no_content.poll_once() == 0 and len(activity.records) == 1


@pytest.mark.parametrize("risk", [Risk.DESTRUCTIVE, Risk.EXTERNAL])
@pytest.mark.asyncio
async def test_mcp_watch_refuses_tools_that_need_approval(risk):
    """Watchers run unattended, so destructive or external tools are never called."""
    host = _FakeHost(risk, "x")
    watch = watchers.MCPToolWatch(_FakeActivity(), host, "steam", {"tool": "checkout"})
    with pytest.raises(RuntimeError):
        await watch.poll_once()
    assert host.calls == 0


@pytest.mark.asyncio
async def test_mcp_watch_runs_reversible_writes():
    """Reversible writes (like processing the documents inbox) run on their own, as in a task."""
    host = _FakeHost(Risk.WRITE, "Procesé 1 archivo")
    activity = _FakeActivity()
    assert await watchers.MCPToolWatch(activity, host, "documents", {"tool": "process_inbox"}).poll_once() == 1
    assert host.calls == 1


def test_mcp_watches_come_from_enabled_servers_with_interval_floor():
    """Only enabled servers' `watch` entries are built, with the minimum interval enforced."""
    servers = {
        "steam": {"watch": [{"tool": "wishlist_deals", "interval_seconds": 5}]},
        "off": {"enabled": False, "watch": [{"tool": "x"}]},
    }
    built = watchers.mcp_watches(_FakeActivity(), _FakeHost(Risk.READ, "", servers))
    assert [w.tool_name for w in built] == ["steam__wishlist_deals"]
    assert built[0].interval == watchers.MCP_WATCH_MIN_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_health_alert_has_cooldown(tmp_path, monkeypatch):
    """A disk over the threshold alerts once, then stays quiet within the cooldown."""
    monkeypatch.setattr(watchers, "health_snapshot", lambda: {"cpu": 10, "memory": 50, "disks": {"C:\\": 99}})
    activity = _FakeActivity()
    watcher = HealthWatcher(activity, WatchState(tmp_path / "state.json"))
    assert await watcher.poll_once() == 1
    assert await watcher.poll_once() == 0
    assert activity.records[0].title.startswith("Disco C:")
