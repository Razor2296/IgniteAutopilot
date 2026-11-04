"""Action tracking: every tool call becomes an activity record; email policy per action; run summary lists all."""

import asyncio
import logging

import pytest

from backend.core.runs import Run, ThreadStore
from backend.core.schemas import EventType, Risk, RunRequest
from backend.processors import agent
from backend.processors.agent import AgentRunner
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
    assert agent.should_email_action(mode, risk, status) is expected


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
    claude = FakeClaude([([tool_use("c1", "workspace__run_command", {"command": "dir\ncls", "cwd": "C:/x"})], "tool_use"), ([text("ok")], "end_turn")])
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
    run.resolve_approval("c1", False)
    await task


@pytest.mark.asyncio
async def test_every_tool_call_is_tracked_and_summarized(tmp_path):
    """Each call produces an 'action' record (not embedded) and the run summary lists all of them."""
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
    assert [email for _, email, _ in actions] == [False, True]
    assert all(remember is False for _, _, remember in actions)
    assert actions[1][0].meta["approval"] == "automática" and actions[1][0].meta["duration_ms"] >= 0
    summary = [r for r, _, _ in activity.entries if r.kind == "run"][0]
    assert "Acciones (2, 1 con cambios)" in summary.detail and "steam · wishlist_add — hecho" in summary.detail
    assert len(summary.meta["actions"]) == 2
