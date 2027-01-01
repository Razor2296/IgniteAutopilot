"""Scheduled MCP execution, retry and handoff tests."""

import logging
from datetime import datetime

import pytest

from backend.core.schemas import ActivityRecord, Risk
from backend.integrations import scheduler
from backend.integrations.watchers import WatchState

logger = logging.getLogger(__name__)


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


def test_scheduled_times_and_latest_slot():
    """'HH:MM' times are validated; the latest slot at or before now may be yesterday's (just after midnight)."""
    times = scheduler.parse_times(["19:00", "03:00", "25:00", "x", "00:00", "03:00"])
    assert times == [(0, 0), (3, 0), (19, 0)]
    assert scheduler.latest_slot(times, datetime(2026, 11, 11, 18, 59)) == datetime(2026, 11, 11, 3, 0)
    assert scheduler.latest_slot(times, datetime(2026, 11, 11, 19, 0)) == datetime(2026, 11, 11, 19, 0)
    assert scheduler.latest_slot([(19, 0)], datetime(2026, 11, 11, 8, 0)) == datetime(2026, 11, 10, 19, 0)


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
    monkeypatch.setattr(scheduler, "SCHEDULE_RETRY_SECONDS", 0)
    now = [datetime(2026, 11, 11, 8, 30)]
    monkeypatch.setattr(scheduler, "datetime", type("D", (datetime,), {"now": classmethod(lambda cls, tz=None: now[0])}))
    batch = "70aaad8c-ff7b-45ce-830c-929660a85581"
    host = _StepHost({"payments__process_payment_inbox": [("Tool timed out after 220s", True), (f"Payment flow:\n✉ factura\nAUTOPILOT_BATCH_ID={batch}", False)],
                      "documents__reconcile_flow": [("Reconciliation: 5 matched", False), ("Reconciliation: 6 matched", False)]})
    activity, state = _FakeActivity(), WatchState(tmp_path / "state.json")
    spec = {"at": ["03:00", "08:00", "12:00"], "steps": ["payments__process_payment_inbox", "documents__reconcile_flow"], "title": "Conciliación"}
    routine = scheduler.ScheduledRoutine(activity, host, state, "payment_reconciliation", spec)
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
    monkeypatch.setattr(scheduler, "SCHEDULE_RETRY_SECONDS", 0)
    host = _StepHost({"documents__reconcile_flow": [("Reconciliation: 1 matched", False)]}, missing=("payments__process_payment_inbox",))
    routine = scheduler.ScheduledRoutine(_FakeActivity(), host, WatchState(tmp_path / "s.json"), "r",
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
    routine = scheduler.ScheduledRoutine(activity, host, WatchState(tmp_path / "s.json"), "partial",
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
    routine = scheduler.ScheduledRoutine(activity, host, WatchState(tmp_path / "s.json"), "review",
                                        {"at": ["00:00"], "steps": [step]})

    assert await routine.poll_once() == 1
    record, = activity.records
    assert record.kind == "run"
    assert record.run_notification.review_notice == "Review case review-1 because the amounts differ."
    assert record.run_notification.metrics["review"] == 1
    assert activity.emails == [False]
    assert host.calls == [step]


@pytest.mark.asyncio
async def test_reconciliation_timeout_does_not_repeat_or_publish(tmp_path, monkeypatch):
    """A dispatched reconciliation may continue after the desktop stops waiting."""
    monkeypatch.setattr(scheduler, "SCHEDULE_RETRY_SECONDS", 0)
    step = "documents__reconcile_flow"
    host = _StepHost({step: [(f"Tool {step} timed out after 900s", True)]})
    routine = scheduler.ScheduledRoutine(
        _FakeActivity(), host, WatchState(tmp_path / "state.json"), "payments",
        {"at": ["00:00"], "steps": [step, "mirror__publish_reconciliation_mirrors"], "no_retry_on_timeout": [step]},
    )
    assert await routine.poll_once() == 1
    assert "timed out" in routine.activity.records[0].detail
    assert await routine.poll_once() == 0
    assert host.calls == [step]


@pytest.mark.asyncio
async def test_scheduled_step_stops_dependents_after_retries_are_exhausted(tmp_path, monkeypatch):
    """A failed intake is retried, then reconciliation is skipped to avoid running on stale inputs."""
    monkeypatch.setattr(scheduler, "SCHEDULE_RETRY_SECONDS", 0)
    host = _StepHost({"payments__process_payment_inbox": [("Connection closed", True)] * 3,
                      "documents__reconcile_flow": [("Reconciliation: 1 matched", False)]})
    routine = scheduler.ScheduledRoutine(_FakeActivity(), host, WatchState(tmp_path / "s.json"), "r",
                                        {"at": ["00:00"], "steps": ["payments__process_payment_inbox", "documents__reconcile_flow"]})
    assert await routine.poll_once() == 1
    assert host.calls == ["payments__process_payment_inbox"] * 3
    assert "Connection closed" in routine.activity.records[0].detail


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["confirmed", "failed", "unconfirmed"])
async def test_scheduled_mirror_publishes_only_the_named_reconciliation(tmp_path, monkeypatch, outcome):
    """The cloud mirror step receives the run id from reconcile and never sweeps historical lots."""
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    monkeypatch.setattr(scheduler, "SCHEDULE_RETRY_SECONDS", 0)
    monkeypatch.setattr(scheduler, "SCHEDULE_STEP_ATTEMPTS", 2)
    final = {"confirmed": ("Dashboard updated.\nAUTOPILOT_AZURE_MIRROR=confirmed", False),
             "failed": ("Update failed", True), "unconfirmed": ("No queued work", False)}
    host = _StepHost({
        "documents__reconcile_flow": [(
            f"Matched.\nAUTOPILOT_PENDING_STEPS=foundry,azure\nAUTOPILOT_AZURE_MIRROR=pending\nAUTOPILOT_RECONCILIATION_ID={run_id}", False,
        )],
        "mirror__publish_reconciliation_mirrors": [("Temporary failure", True), final[outcome]],
    })
    activity = _FakeActivity()
    routine = scheduler.ScheduledRoutine(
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
    routine = scheduler.ScheduledRoutine(
        _FakeActivity(), host, WatchState(tmp_path / "s.json"), "mirror-skip",
        {"at": ["00:00"], "steps": ["documents__reconcile_flow", "mirror__publish_reconciliation_mirrors"]},
    )
    assert await routine.poll_once() == 1
    assert host.calls == ["documents__reconcile_flow"]


def test_schedule_times_come_from_settings():
    """`at: "reconcile_times"` reads AUTOPILOT_RECONCILE_TIMES from autopilot.env (03, 08, 12, 16, 19 and 00 h)."""
    routine = scheduler.ScheduledRoutine(_FakeActivity(), _StepHost({}), WatchState(), "payment_reconciliation",
                                        {"at": "reconcile_times", "steps": ["documents__reconcile_flow"]})
    assert routine.times == [(0, 0), (3, 0), (8, 0), (12, 0), (16, 0), (19, 0)]
