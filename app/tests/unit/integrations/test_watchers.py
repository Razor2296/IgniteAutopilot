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


def _ignite_row(extracted_info: object) -> dict:
    """One `ignite.extractions` row as the watcher query returns it."""
    return {
        "id": "x", "file_name": "factura.pdf", "file_type": "application/pdf", "media_type": "doc",
        "file_size_bytes": 20480, "template_used": "Invoice_Standard", "llm_provider": "gemini", "model_used": "flash",
        "duration_seconds": 3.2, "total_tokens": 900, "extracted_info": extracted_info,
    }


def test_format_extraction_lists_fields():
    """The shape Ignite API stores ({row_1: {Field: {value, confidence, ...}}}) lists every field."""
    info = {"row_1": {"Importe_Total": {"code": "005", "value": "120.00", "confidence": 98}, "RUC": {"value": "20123"}}}
    record = format_extraction(_ignite_row(info))
    assert record.title == "Ignite API procesó factura.pdf"
    assert "Importe_Total: 120.00" in record.detail and "RUC: 20123" in record.detail
    assert "Fila" not in record.detail


def test_format_extraction_multi_row_labels_each_row():
    """Table extractions get one header per row."""
    info = {"row_2": {"Monto": {"value": "20"}}, "row_1": {"Monto": {"value": "10"}}}
    detail = format_extraction(_ignite_row(info)).detail
    assert detail.index("Fila 1:") < detail.index("Monto: 10") < detail.index("Fila 2:") < detail.index("Monto: 20")


def test_format_extraction_caps_fields_and_values(monkeypatch):
    """The field count and value length follow modules.json; no dangling row header after the cap."""
    monkeypatch.setattr(watchers, "IGNITE_FIELDS_MAX", 2)
    monkeypatch.setattr(watchers, "IGNITE_VALUE_MAX_CHARS", 5)
    info = {"row_1": {"A": {"value": "1234567890"}, "B": {"value": "b"}}, "row_2": {"C": {"value": "c"}}}
    detail = format_extraction(_ignite_row(info)).detail
    assert "A: 12345" in detail and "1234567890" not in detail and "B: b" in detail
    assert "C: c" not in detail and "Fila 2:" not in detail


def test_format_extraction_without_fields():
    """An empty extraction still notifies, without the fields section."""
    detail = format_extraction(_ignite_row({})).detail
    assert "Campos extraídos" not in detail and "Invoice_Standard" in detail


class _FakeActivity:
    """Collects recorded activity."""

    def __init__(self) -> None:
        """Start empty."""
        self.records: list[ActivityRecord] = []
        self.emails = []

    async def record(self, record: ActivityRecord, email: bool = True) -> int:
        """Store the record."""
        self.records.append(record)
        self.emails.append(email)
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
