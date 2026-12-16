"""Watchers: folder snapshot diffs, Ignite API extraction notices and health alert cooldown."""

import logging
from datetime import datetime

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


def test_scheduled_times_and_latest_slot():
    """'HH:MM' times are validated; the latest slot at or before now may be yesterday's (just after midnight)."""
    times = watchers.parse_times(["19:00", "03:00", "25:00", "x", "00:00", "03:00"])
    assert times == [(0, 0), (3, 0), (19, 0)]
    assert watchers.latest_slot(times, datetime(2026, 11, 11, 18, 59)) == datetime(2026, 11, 11, 3, 0)
    assert watchers.latest_slot(times, datetime(2026, 11, 11, 19, 0)) == datetime(2026, 11, 11, 19, 0)
    assert watchers.latest_slot([(19, 0)], datetime(2026, 11, 11, 8, 0)) == datetime(2026, 11, 10, 19, 0)


class _StepHost:
    """MCP host stand-in for scheduled steps: per-tool scripted (text, is_error) answers."""

    def __init__(self, answers: dict, risk: Risk = Risk.WRITE, missing: tuple = ()) -> None:
        """Keep the scripted answers."""
        self.answers = {name: list(items) for name, items in answers.items()}
        self.risk, self.missing, self.calls, self.arguments = risk, missing, [], []
        self.registry = {"servers": {}}

    def tool(self, name):
        """A ToolInfo-like object, or None for a server that is not connected yet."""
        return None if name in self.missing else type("T", (), {"risk": self.risk})()

    async def call(self, name, arguments):
        """Pop the next scripted answer."""
        self.calls.append(name)
        self.arguments.append(dict(arguments))
        return self.answers[name].pop(0)


@pytest.mark.asyncio
async def test_scheduled_routine_runs_steps_in_order_once_per_slot_and_catches_up(tmp_path, monkeypatch):
    """At a scheduled time the intake runs, then the reconciliation; a failed step is retried; the same slot never runs twice;
    a slot missed while the PC was off runs once at the next check (owner decisions 2026-11-11)."""
    monkeypatch.setattr(watchers, "SCHEDULE_RETRY_SECONDS", 0)
    now = [datetime(2026, 11, 11, 8, 30)]
    monkeypatch.setattr(watchers, "datetime", type("D", (datetime,), {"now": classmethod(lambda cls, tz=None: now[0])}))
    batch = "70aaad8c-ff7b-45ce-830c-929660a85581"
    host = _StepHost({"payments__process_payment_inbox": [("Tool timed out after 220s", True), (f"Payment flow:\n✉ factura\nAUTOPILOT_BATCH_ID={batch}", False)],
                      "documents__reconcile_flow": [("Reconciliation: 5 matched", False), ("Reconciliation: 6 matched", False)]})
    activity, state = _FakeActivity(), WatchState(tmp_path / "state.json")
    spec = {"at": ["03:00", "08:00", "12:00"], "steps": ["payments__process_payment_inbox", "documents__reconcile_flow"], "title": "Conciliación"}
    routine = watchers.ScheduledRoutine(activity, host, state, "payment_reconciliation", spec)
    assert await routine.poll_once() == 1, "the 08:00 slot (missed or just reached) runs at the first check"
    assert host.calls == ["payments__process_payment_inbox", "payments__process_payment_inbox", "documents__reconcile_flow"]
    assert host.arguments[-1] == {"batch_id": batch, "scheduled": True}
    assert "✉ factura" in activity.records[0].detail and "5 matched" in activity.records[0].detail
    now[0] = datetime(2026, 11, 11, 11, 59)
    assert await routine.poll_once() == 0, "08:00 already ran"
    now[0] = datetime(2026, 11, 11, 12, 0)
    host.answers["payments__process_payment_inbox"] = [("", False)]
    assert await routine.poll_once() == 1 and activity.records[-1].detail == "Reconciliation: 6 matched"


@pytest.mark.asyncio
async def test_scheduled_step_reports_a_cloud_node_that_never_connected(tmp_path, monkeypatch):
    """A missing prerequisite is reported and dependent scheduled steps do not run."""
    monkeypatch.setattr(watchers, "SCHEDULE_RETRY_SECONDS", 0)
    host = _StepHost({"documents__reconcile_flow": [("Reconciliation: 1 matched", False)]}, missing=("payments__process_payment_inbox",))
    routine = watchers.ScheduledRoutine(_FakeActivity(), host, WatchState(tmp_path / "s.json"), "r",
                                        {"at": ["00:00"], "steps": ["payments__process_payment_inbox", "documents__reconcile_flow"]})
    assert await routine.poll_once() == 1
    assert host.calls == [] and routine.activity.records[0].detail.startswith("✖ payments__process_payment_inbox")


@pytest.mark.asyncio
async def test_scheduled_partial_reconciliation_is_visible_without_review_cases(tmp_path):
    """A reporting failure needs attention even if every payment matched."""
    step = "documents__reconcile_flow"
    output = "AUTOPILOT_PENDING_STEPS=azure\nAUTOPILOT_AZURE_MIRROR=pending"
    host = _StepHost({step: [(output, False)]})
    activity = _FakeActivity()
    routine = watchers.ScheduledRoutine(activity, host, WatchState(tmp_path / "s.json"), "partial",
                                        {"at": ["00:00"], "steps": [step]})
    assert await routine.poll_once() == 1
    record, = activity.records
    assert record.kind == "run" and record.run_notification.pending_steps == ["azure"]
    assert activity.emails == [False]
    assert host.calls == [step]


@pytest.mark.asyncio
async def test_scheduled_reconciliation_logs_review_without_duplicate_notice(tmp_path):
    """Scheduled actionable advice uses the owner run notification without executing the advice."""
    step = "documents__reconcile_flow"
    output = ("Reconciliation: 0 matched, 1 to review, 0 invoices pending payment, 0 unidentified payments, 0 bank charges.\n"
              "AUTOPILOT_REVIEW_REQUEST=Review case review-1 because the amounts differ.")
    host = _StepHost({step: [(output, False)]})
    activity = _FakeActivity()
    routine = watchers.ScheduledRoutine(activity, host, WatchState(tmp_path / "s.json"), "review",
                                        {"at": ["00:00"], "steps": [step]})

    assert await routine.poll_once() == 1
    record, = activity.records
    assert record.kind == "run"
    assert record.run_notification.review_notice == "Review case review-1 because the amounts differ."
    assert record.run_notification.metrics["review"] == 1
    assert activity.emails == [False]
    assert host.calls == [step]


@pytest.mark.asyncio
async def test_scheduled_step_stops_dependents_after_retries_are_exhausted(tmp_path, monkeypatch):
    """A failed intake is retried, then reconciliation is skipped to avoid running on stale inputs."""
    monkeypatch.setattr(watchers, "SCHEDULE_RETRY_SECONDS", 0)
    host = _StepHost({"payments__process_payment_inbox": [("Connection closed", True)] * 3,
                      "documents__reconcile_flow": [("Reconciliation: 1 matched", False)]})
    routine = watchers.ScheduledRoutine(_FakeActivity(), host, WatchState(tmp_path / "s.json"), "r",
                                        {"at": ["00:00"], "steps": ["payments__process_payment_inbox", "documents__reconcile_flow"]})
    assert await routine.poll_once() == 1
    assert host.calls == ["payments__process_payment_inbox"] * 3
    assert "Connection closed" in routine.activity.records[0].detail


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["confirmed", "failed", "unconfirmed"])
async def test_scheduled_mirror_publishes_only_the_named_reconciliation(tmp_path, monkeypatch, outcome):
    """The cloud mirror step receives the run id from reconcile and never sweeps historical lots."""
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    monkeypatch.setattr(watchers, "SCHEDULE_RETRY_SECONDS", 0)
    monkeypatch.setattr(watchers, "SCHEDULE_STEP_ATTEMPTS", 2)
    final = {"confirmed": ("Dashboard updated.\nAUTOPILOT_AZURE_MIRROR=confirmed", False),
             "failed": ("Update failed", True), "unconfirmed": ("No queued work", False)}
    host = _StepHost({
        "documents__reconcile_flow": [(
            f"Matched.\nAUTOPILOT_PENDING_STEPS=foundry,azure\nAUTOPILOT_AZURE_MIRROR=pending\nAUTOPILOT_RECONCILIATION_ID={run_id}", False,
        )],
        "mirror__publish_reconciliation_mirrors": [("Temporary failure", True), final[outcome]],
    })
    activity = _FakeActivity()
    routine = watchers.ScheduledRoutine(
        activity, host, WatchState(tmp_path / "s.json"), "mirror",
        {"at": ["00:00"], "steps": ["documents__reconcile_flow", "mirror__publish_reconciliation_mirrors"]},
    )
    assert await routine.poll_once() == 1
    assert host.calls == ["documents__reconcile_flow"] + ["mirror__publish_reconciliation_mirrors"] * 2
    assert host.arguments[1:] == [{"run_id": run_id}] * 2
    notice = activity.records[0].run_notification
    assert notice.azure_mirror == ("confirmed" if outcome == "confirmed" else "pending")
    assert notice.pending_steps == (["foundry"] if outcome == "confirmed" else ["foundry", "azure"])
    assert notice.failed_actions == int(outcome == "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["There are no payment documents waiting for reconciliation.",
                                    "AUTOPILOT_AWAITING_APPROVAL=true\nAUTOPILOT_RECONCILIATION_ID=eb04841b-edc2-427a-a795-9987735453e8"])
async def test_scheduled_mirror_skips_without_reconciliation_id(tmp_path, output):
    """Without a named run id the schedule skips mirror publication instead of sweeping pending lots."""
    host = _StepHost({
        "documents__reconcile_flow": [(output, False)],
        "mirror__publish_reconciliation_mirrors": [("should not run", False)],
    })
    routine = watchers.ScheduledRoutine(
        _FakeActivity(), host, WatchState(tmp_path / "s.json"), "mirror-skip",
        {"at": ["00:00"], "steps": ["documents__reconcile_flow", "mirror__publish_reconciliation_mirrors"]},
    )
    assert await routine.poll_once() == 1
    assert host.calls == ["documents__reconcile_flow"]


def test_schedule_times_come_from_settings():
    """`at: "reconcile_times"` reads AUTOPILOT_RECONCILE_TIMES from autopilot.env (03, 08, 12, 16, 19 and 00 h)."""
    routine = watchers.ScheduledRoutine(_FakeActivity(), _StepHost({}), WatchState(), "payment_reconciliation",
                                        {"at": "reconcile_times", "steps": ["documents__reconcile_flow"]})
    assert routine.times == [(0, 0), (3, 0), (8, 0), (12, 0), (16, 0), (19, 0)]


@pytest.mark.asyncio
async def test_health_alert_has_cooldown(tmp_path, monkeypatch):
    """A disk over the threshold alerts once, then stays quiet within the cooldown."""
    monkeypatch.setattr(watchers, "health_snapshot", lambda: {"cpu": 10, "memory": 50, "disks": {"C:\\": 99}})
    activity = _FakeActivity()
    watcher = HealthWatcher(activity, WatchState(tmp_path / "state.json"))
    assert await watcher.poll_once() == 1
    assert await watcher.poll_once() == 0
    assert activity.records[0].title.startswith("Disco C:")
