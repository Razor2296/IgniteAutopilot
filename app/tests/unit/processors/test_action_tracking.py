"""Action tracking: every tool call becomes an activity record; email policy per action; run summary lists all."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from backend.core.schemas import EventType, Risk, RunRequest
from backend.integrations import notifier
from backend.processes import registry
from backend.processors import agent
from backend.processors.agent import AgentRunner
from backend.processors.runs import Run, ThreadStore
from backend.tools.mcp_host import PLAIN_SUMMARY_ARG, with_plain_summary
from tests.unit.processors.test_agent_loop import FakeClaude, FakeHost, text, tool_use

logger = logging.getLogger(__name__)


class RecordingActivity:
    """Activity log double that keeps (record, email, remember)."""

    def __init__(self) -> None:
        """Start empty."""
        self.entries = []

    async def record(self, record, email=True, remember=True):
        """Keep the record and the delivery flags."""
        self.entries.append((record, email, remember))
        return len(self.entries)


@pytest.mark.parametrize(("mode", "risk", "status", "expected"), [
    ("changes", Risk.READ, "ok", False),
    ("changes", Risk.WRITE, "ok", True),
    ("changes", Risk.EXTERNAL, "denied", True),
    ("changes", Risk.READ, "error", True),
    ("all", Risk.READ, "ok", True),
    ("none", Risk.DESTRUCTIVE, "ok", False),
])
def test_should_email_action(mode, risk, status, expected):
    """Successful reads are summarized; anything that changes, fails or is denied is emailed at once."""
    assert notifier.should_email_action(mode, risk, status) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_reconciliation_activity_stays_silent(tmp_path, failed):
    """Neither processing failures nor completed drafts trigger the task summary email."""
    name = "documents__reconcile_payments"
    reference = "eb04841b-edc2-427a-a795-9987735453e8"
    approval = "45a66af4-1341-4f71-929a-5d4846809d14"

    async def call(tool, arguments):
        """Return a cache failure or a newly staged proposal."""
        if failed:
            return "Missing extraction", True
        return (f"AUTOPILOT_AWAITING_APPROVAL=true\nAUTOPILOT_RECONCILIATION_ID={reference}\n"
                f"AUTOPILOT_APPROVAL_CALL={approval}", False)

    host = FakeHost({name: Risk.READ})
    host.call = call
    brain = FakeClaude([([tool_use("c1", name, {})], "tool_use"), ([text("ok")], "end_turn")])
    activity = RecordingActivity()
    runner = AgentRunner(host, ThreadStore(tmp_path / "threads"), activity=activity, memory=None, brain_factory=lambda provider: brain)
    run = Run("thr_reconciliation")
    await runner.execute(run, RunRequest(text="Review"))
    assert [email for _, email, _ in activity.entries] == [False, False]
    result = next(event.data for event in run.events if event.type == EventType.TOOL_RESULT)
    assert result.get("pending_decision") == (None if failed else {"run_id": "proposal_" + reference, "call_id": approval})


def test_approval_labels():
    """The approval column says who authorized the action."""
    assert agent.approval_label(False, False, Risk.READ, "ok") == "automática"
    assert agent.approval_label(True, False, Risk.EXTERNAL, "ok") == "aprobada por ti"
    assert agent.approval_label(False, True, Risk.DESTRUCTIVE, "ok") == "aprobada por 'Aprobar por mí'"
    assert agent.approval_label(True, False, Risk.EXTERNAL, "denied") == "denegada por ti"


def test_display_arguments_shortens_but_keeps_structure():
    """Approval cards get the real structure (no JSON string), with long values cut."""
    shown = agent.display_arguments({"command": "x" * 3000, "appids": list(range(30)), "cwd": "C:/a"})
    assert len(shown["command"]) == agent.APPROVAL_VALUE_CHARS + 1 and shown["command"].endswith("…")
    assert len(shown["appids"]) == agent.APPROVAL_LIST_ITEMS + 1 and shown["appids"][-1] == "… y 10 más"
    assert shown["cwd"] == "C:/a"


@pytest.mark.asyncio
async def test_approval_event_carries_friendly_fields(tmp_path):
    """The approval event has structured arguments, the connector title and the tool description."""
    claude = FakeClaude([([tool_use("c1", "workspace__run_command", {"command": "dir\ncls", "cwd": "C:/x",
                                                                      "plain_summary": "Ver  qué archivos hay en la carpeta"})], "tool_use"),
                         ([text("ok")], "end_turn")])
    host = FakeHost({"workspace__run_command": Risk.DESTRUCTIVE})
    host.registry = {"servers": {"workspace": {"title": "Archivos y código"}}}
    runner = AgentRunner(host, ThreadStore(tmp_path / "threads"), activity=None, memory=None, brain_factory=lambda provider: claude)
    run = Run("thr_track02")
    task = asyncio.create_task(runner.execute(run, RunRequest(text="limpia")))
    for _ in range(200):
        if any(e.type == EventType.APPROVAL_REQUIRED for e in run.events):
            break
        await asyncio.sleep(0.01)
    event = next(e for e in run.events if e.type == EventType.APPROVAL_REQUIRED)
    assert event.data["arguments"] == {"command": "dir\ncls", "cwd": "C:/x"}
    assert event.data["server_title"] == "Archivos y código" and event.data["tool"] == "run_command"
    assert event.data["summary"] == "Ver qué archivos hay en la carpeta", "the card leads with the model's plain-language line"
    run.resolve_approval("c1", True)
    await task
    assert host.calls == [("workspace__run_command", {"command": "dir\ncls", "cwd": "C:/x"})], "plain_summary never reaches the MCP server"


def test_plain_summary_is_asked_only_of_tools_that_may_wait_for_approval():
    """Destructive and external tools require plain_summary; read/write tools and tools that already use the name stay as they are."""
    schema = {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}
    gated = with_plain_summary(schema)
    assert gated["required"] == ["command", PLAIN_SUMMARY_ARG] and PLAIN_SUMMARY_ARG in gated["properties"] and "plain_summary" not in schema["properties"]
    own = {"type": "object", "properties": {PLAIN_SUMMARY_ARG: {"type": "string"}}}
    assert with_plain_summary(own) is own
    assert agent.split_plain_summary({"a": 1, PLAIN_SUMMARY_ARG: "x"}, Risk.READ, {}) == ({"a": 1, PLAIN_SUMMARY_ARG: "x"}, "")
    assert agent.split_plain_summary({PLAIN_SUMMARY_ARG: "x"}, Risk.DESTRUCTIVE, own) == ({PLAIN_SUMMARY_ARG: "x"}, "")
    assert agent.split_plain_summary({"a": 1, PLAIN_SUMMARY_ARG: "Enviar el correo"}, Risk.EXTERNAL, {}) == ({"a": 1}, "Enviar el correo")


@pytest.mark.asyncio
async def test_every_tool_call_is_tracked_and_summarized(tmp_path):
    """Each call is tracked, but per-action emails stay disabled; the run summary carries the final result."""
    claude = FakeClaude([
        ([tool_use("c1", "steam__owned_games", {}), tool_use("c2", "steam__wishlist_add", {"appids": [1]})], "tool_use"),
        ([text("Listo")], "end_turn"),
    ])
    host = FakeHost({"steam__owned_games": Risk.READ, "steam__wishlist_add": Risk.WRITE})
    activity = RecordingActivity()
    runner = AgentRunner(host, ThreadStore(tmp_path / "threads"), activity=activity, memory=None, brain_factory=lambda provider: claude)
    run = Run("thr_track01")
    await runner.execute(run, RunRequest(text="armame una wishlist"))
    actions = [(r, email, remember) for r, email, remember in activity.entries if r.kind == "action"]
    assert [r.meta["tool"] for r, _, _ in actions] == ["owned_games", "wishlist_add"]
    assert [email for _, email, _ in actions] == [False, False]
    assert all(remember is False for _, _, remember in actions)
    assert actions[1][0].meta["approval"] == "automática" and actions[1][0].meta["duration_ms"] >= 0
    summary = [r for r, _, _ in activity.entries if r.kind == "run"][0]
    assert "Acciones (2, 1 con cambios)" in summary.detail and "steam · wishlist_add — hecho" in summary.detail
    assert len(summary.meta["actions"]) == 2
    assert summary.run_notification is not None
    assert summary.run_notification.answer == "Listo" and summary.run_notification.task == "armame una wishlist"


def test_email_task_title_uses_introductory_sentence():
    """Tool arguments and long instructions do not become email subject lines."""
    assert notifier.email_task_title("Prueba E2E del lote 08EEDF6A. Ejecuta documents__reconcile_payments") == "Prueba E2E del lote 08EEDF6A"
    assert not notifier.email_task_title("Ejecuta documents__reconcile_payments en C:\\privado")


def test_email_request_excerpt_keeps_natural_language_before_paths():
    """Folder paths stay out of the emailed request while the Spanish ask remains readable."""
    text = "Conciliá facturas y comprobantes de C:\\Users\\julcu\\OneDrive\\Ignite API\\Autopilot\\release\\E2E"
    assert notifier.email_request_excerpt(text) == "Conciliá facturas y comprobantes de"
    assert "documents__reconcile_payments" not in notifier.email_request_excerpt(
        "Revisa el lote y ejecuta documents__reconcile_payments language=es"
    )


@pytest.mark.asyncio
async def test_second_case_uses_agent_and_general_mail_without_payment_hooks(tmp_path, monkeypatch):
    """A second handler coexists with payment reconciliation and uses the ordinary task pipeline."""
    name = "example__lookup"
    handler = SimpleNamespace(MODULE_ID="example", TOOLS={name},
                              interpret=lambda result, args: ({"example_value": result}, {}))
    cases = (*registry.USE_CASES, SimpleNamespace(handler=handler))
    handlers, tools, _, _ = registry.index_cases(cases)
    monkeypatch.setattr(registry, "HANDLERS", handlers)
    monkeypatch.setattr(registry, "BY_TOOL", tools)
    host = FakeHost({name: Risk.READ})
    brain = FakeClaude([([tool_use("c1", name, {})], "tool_use"), ([text("ok")], "end_turn")])
    activity = RecordingActivity()
    runner = AgentRunner(host, ThreadStore(tmp_path / "threads"), activity=activity, brain_factory=lambda provider: brain)
    await runner.execute(Run("thr_example"), RunRequest(text="Look up an example"))
    assert host.calls == [(name, {})]
    record, email, _ = activity.entries[-1]
    assert email and record.run_notification.module == registry.DEFAULT_EMAIL_MODULE
    assert record.meta["actions"][0]["example_value"] == "result of example__lookup"
