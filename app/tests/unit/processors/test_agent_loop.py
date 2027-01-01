"""Agent loop with a scripted fake Claude and a fake MCP host (no network, no subprocess)."""

import asyncio
import copy
import logging

import pytest

from backend.core.i18n import tr
from backend.core.schemas import EventType, Risk, RunRequest, RunState, ToolInfo
from backend.core.settings import get_settings
from backend.processors.agent import EMPTY_REPLY_NUDGE, AgentRunner, fallback_for, trim_history
from backend.processors.brains import BrainError, BrainReply
from backend.processors.runs import Run, ThreadStore

logger = logging.getLogger(__name__)


def text(value: str) -> dict:
    """Build a text block."""
    return {"type": "text", "text": value}


def tool_use(call_id: str, name: str, arguments: dict) -> dict:
    """Build a tool_use block."""
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


class FakeClaude:
    """Brain double: returns scripted replies and records every request."""

    def __init__(self, script: list) -> None:
        """Keep the scripted (content, stop_reason) pairs."""
        self.script = list(script)
        self.requests: list[dict] = []
        self.providers: list[str] = []

    async def step(self, model, system, tools, messages, max_tokens):
        """Record a snapshot of the request (the agent keeps mutating its lists) and pop the next reply."""
        self.requests.append(copy.deepcopy({"model": model, "system": system, "messages": messages}))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        content, stop = item
        return BrainReply(copy.deepcopy(content), stop)


class FakeHost:
    """MCP host double with fixed tools and canned results."""

    def __init__(self, risks: dict[str, Risk]) -> None:
        """Register one tool per (qualified name, risk)."""
        self.tools = {
            name: ToolInfo(server=name.split("__")[0], name=name.split("__")[1], qualified_name=name, risk=risk)
            for name, risk in risks.items()
        }
        self.calls: list[tuple[str, dict]] = []

    def claude_tools(self) -> list[dict]:
        """Return the tools in Anthropic format."""
        return [{"name": name, "description": "", "input_schema": {"type": "object"}} for name in self.tools]

    def tool(self, name: str):
        """Return a registered tool."""
        return self.tools.get(name)

    def risk_of(self, name: str) -> Risk:
        """Return the tool risk (destructive when unknown)."""
        tool = self.tools.get(name)
        return tool.risk if tool else Risk.DESTRUCTIVE

    async def call(self, name: str, arguments: dict):
        """Record the call and return a canned result."""
        self.calls.append((name, arguments))
        return f"result of {name}", False


def make_runner(tmp_path, script, risks):
    """Return (runner, fake claude, fake host)."""
    claude = FakeClaude(script)
    host = FakeHost(risks)
    def factory(provider: str) -> FakeClaude:
        """Return the shared fake brain, remembering the provider asked for."""
        claude.providers.append(provider)
        return claude

    runner = AgentRunner(host, ThreadStore(tmp_path / "threads"), activity=None, memory=None, brain_factory=factory)
    return runner, claude, host


def types_of(run: Run) -> list[EventType]:
    """Return the event types emitted by a run."""
    return [event.type for event in run.events]


@pytest.mark.asyncio
async def test_unavailable_rules_stop_reconciliation_before_another_extraction(tmp_path, monkeypatch):
    """A broken installation cannot be repaired by asking the model for another attempt."""
    name = "documents__reconcile_payments"
    script = [([tool_use("t1", name, {}), tool_use("t2", "documents__extract_document", {})], "tool_use")]
    runner, brain, host = make_runner(tmp_path, script, {name: Risk.READ})

    async def unavailable_rules(tool, arguments):
        """Simulate a failed rules preflight."""
        host.calls.append((tool, arguments))
        return "Duplicate dbt models\nAUTOPILOT_DBT_UNAVAILABLE=true", True

    monkeypatch.setattr(host, "call", unavailable_rules)
    run = Run("thr_duplicate")
    await runner.execute(run, RunRequest(text="Reconcile"))
    assert run.state is RunState.FAILED
    assert len(host.calls) == len(brain.requests) == 1
    assert types_of(run)[-2:] == [EventType.ERROR, EventType.DONE]
    assert run.events[-2].data["text"] == "Duplicate dbt models"
    results = runner.threads.load("thr_duplicate")["messages"][-1]["content"]
    assert [item["tool_use_id"] for item in results] == ["t1", "t2"]


@pytest.mark.asyncio
async def test_read_tool_runs_without_approval_and_thread_is_saved(tmp_path):
    """A read tool executes directly; the answer and the tool step land in the transcript."""
    script = [
        ([text("Reviso."), tool_use("t1", "system__system_health", {})], "tool_use"),
        ([text("Todo bien.")], "end_turn"),
    ]
    runner, claude, host = make_runner(tmp_path, script, {"system__system_health": Risk.READ})
    run = Run("thr_agent01")
    await runner.execute(run, RunRequest(text="¿Cómo está mi equipo?"))
    assert run.state is RunState.DONE
    assert host.calls == [("system__system_health", {})]
    assert EventType.APPROVAL_REQUIRED not in types_of(run)
    tool_results = claude.requests[1]["messages"][-1]["content"]
    assert tool_results[0]["type"] == "tool_result" and tool_results[0]["tool_use_id"] == "t1"
    saved = runner.threads.load("thr_agent01")
    assert [item["role"] for item in saved["transcript"]] == ["user", "assistant", "tool", "assistant"]


@pytest.mark.asyncio
async def test_destructive_tool_waits_and_runs_when_approved(tmp_path):
    """A destructive tool emits approval_required and only runs after approval."""
    script = [([tool_use("t2", "workspace__run_command", {"command": "x"})], "tool_use"), ([text("Hecho.")], "end_turn")]
    runner, _claude, host = make_runner(tmp_path, script, {"workspace__run_command": Risk.DESTRUCTIVE})
    run = Run("thr_agent02")
    task = asyncio.create_task(runner.execute(run, RunRequest(text="ejecuta x")))
    for _ in range(100):
        if run.approvals:
            break
        await asyncio.sleep(0.01)
    assert host.calls == []
    assert run.resolve_approval("t2", True)
    await task
    assert host.calls == [("workspace__run_command", {"command": "x"})]
    assert EventType.APPROVAL_RESOLVED in types_of(run)


@pytest.mark.asyncio
async def test_denied_tool_is_not_executed_and_claude_is_told(tmp_path):
    """A denied call never reaches the host; Claude receives an error tool_result."""
    script = [([tool_use("t3", "email__send_email", {"to": "a@b.c"})], "tool_use"), ([text("Ok, no lo envío.")], "end_turn")]
    runner, claude, host = make_runner(tmp_path, script, {"email__send_email": Risk.EXTERNAL})
    run = Run("thr_agent03")
    task = asyncio.create_task(runner.execute(run, RunRequest(text="manda correo")))
    for _ in range(100):
        if run.approvals:
            break
        await asyncio.sleep(0.01)
    run.resolve_approval("t3", False)
    await task
    assert host.calls == []
    result = claude.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "denied" in result["content"]


@pytest.mark.asyncio
async def test_approve_for_me_skips_the_gate(tmp_path):
    """With approve_for_me the destructive call runs immediately."""
    script = [([tool_use("t4", "workspace__delete_path", {"path": "x"})], "tool_use"), ([text("Listo.")], "end_turn")]
    runner, _claude, host = make_runner(tmp_path, script, {"workspace__delete_path": Risk.DESTRUCTIVE})
    run = Run("thr_agent04")
    await runner.execute(run, RunRequest(text="borra x", approve_for_me=True))
    assert host.calls == [("workspace__delete_path", {"path": "x"})]
    assert EventType.APPROVAL_REQUIRED not in types_of(run)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["approve", "reject"])
async def test_mcp_task_redirects_to_authenticated_decision(tmp_path, choice):
    """A relayed instruction neither decides by itself nor creates a second approval card."""
    name = "documents__approve_reconciliation_test"
    arguments = {"run_id": "test-id", "decision": choice, "reason": "Checked"}
    script = [([tool_use("decision", name, arguments)], "tool_use"), ([text("OK")], "end_turn")]
    runner, _, host = make_runner(tmp_path, script, {name: Risk.DESTRUCTIVE})
    run = Run("thr_redirect")
    request = RunRequest(text=choice)
    request._from_mcp = True
    await asyncio.wait_for(runner.execute(run, request), timeout=5)
    assert not host.calls and EventType.APPROVAL_REQUIRED not in types_of(run)
    result = next(e for e in run.events if e.type == EventType.TOOL_RESULT)
    assert result.data["decision_redirect"] == {
        "reconciliation_id": "test-id", "next_tool": "reconciliation_status", "decision_tool": "decide_task",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [True, False, None])
async def test_proposal_requires_explicit_decision(tmp_path, choice):
    """Approve-for-me cannot bypass the gate and cancellation never becomes a rejection."""
    name = "documents__approve_reconciliation_test"
    arguments = {"run_id": "test-id", "decision": "approve", "reason": "Matches", "actor": "forged"}
    script = [([tool_use("decision", name, arguments)], "tool_use"), ([text("OK")], "end_turn")]
    runner, _, host = make_runner(tmp_path, script, {name: Risk.DESTRUCTIVE})
    run = Run("thr_proposal")
    task = asyncio.create_task(runner.execute(run, RunRequest(text="Review", approve_for_me=True)))
    for _ in range(100):
        if run.approvals:
            break
        await asyncio.sleep(0.01)
    assert run.approvals and not host.calls
    if choice is None:
        run.cancel()
    else:
        assert run.resolve_approval("decision", choice, actor="reviewer", reason="Checked")
    await task
    if choice is None:
        assert not host.calls
    else:
        assert host.calls == [(name, {"run_id": "test-id", "actor": "reviewer", "reason": "Checked",
                                      "decision": "approve" if choice else "reject"})]


@pytest.mark.asyncio
async def test_desktop_chat_records_the_owner_decision_without_a_card(tmp_path, monkeypatch):
    """The Ignite chat message is the decision. The desktop must not open a second card."""
    monkeypatch.setattr("backend.processors.agent.approval_aliases", lambda: [])
    name = "documents__approve_reconciliation_test"
    arguments = {"run_id": "test-id", "decision": "approve", "reason": "Lo apruebo.", "actor": "forged"}
    script = [([tool_use("decision", name, arguments)], "tool_use"), ([text("OK")], "end_turn")]
    runner, _, host = make_runner(tmp_path, script, {name: Risk.DESTRUCTIVE})
    runner.owner_resolver = lambda reviewer="": "julian"
    run = Run("thr_chat_decision")
    await asyncio.wait_for(runner.execute(run, RunRequest(text="Lo apruebo.", approve_for_me=True)), timeout=5)
    assert EventType.APPROVAL_REQUIRED not in types_of(run)
    assert host.calls == [(name, {"run_id": "test-id", "decision": "approve", "reason": "Lo apruebo.", "actor": "julian"})]


@pytest.mark.asyncio
async def test_desktop_chat_refuses_a_decision_without_an_owner(tmp_path, monkeypatch):
    """A desktop decision without a signed-in owner stays in the chat and does not open a card."""
    monkeypatch.setattr("backend.processors.agent.approval_aliases", lambda: [])
    name = "documents__approve_reconciliation_test"
    arguments = {"run_id": "test-id", "decision": "approve", "reason": "Lo apruebo."}
    script = [([tool_use("decision", name, arguments)], "tool_use"), ([text("OK")], "end_turn")]
    runner, _, host = make_runner(tmp_path, script, {name: Risk.DESTRUCTIVE})
    runner.owner_resolver = lambda reviewer="": ""
    run = Run("thr_chat_owner")
    await asyncio.wait_for(runner.execute(run, RunRequest(text="Lo apruebo.")), timeout=5)
    assert not host.calls and EventType.APPROVAL_REQUIRED not in types_of(run)
    result = next(event for event in run.events if event.type == EventType.TOOL_RESULT)
    assert result.data["status"] == "denied"


@pytest.mark.asyncio
async def test_named_reviewer_votes_without_a_card(tmp_path, monkeypatch):
    """The user named in the chat is the voter when that saved credential matches."""
    monkeypatch.setattr("backend.processors.agent.approval_aliases", lambda: [])
    name = "documents__approve_reconciliation_test"
    arguments = {"run_id": "test-id", "decision": "approve", "reason": "Lo confirmo.", "reviewer": "razor", "actor": "forged"}
    script = [([tool_use("decision", name, arguments)], "tool_use"), ([text("OK")], "end_turn")]
    runner, _, host = make_runner(tmp_path, script, {name: Risk.DESTRUCTIVE})
    runner.owner_resolver = lambda reviewer="": "razor" if reviewer == "razor" else ""
    run = Run("thr_named_reviewer")
    await asyncio.wait_for(runner.execute(run, RunRequest(text="Como razor, lo confirmo.")), timeout=5)
    assert EventType.APPROVAL_REQUIRED not in types_of(run)
    assert host.calls == [(name, {"run_id": "test-id", "decision": "approve", "reason": "Lo confirmo.", "actor": "razor"})]


@pytest.mark.asyncio
async def test_reviewer_queue_uses_the_verified_user(tmp_path, monkeypatch):
    """The queue is loaded for the verified user and does not open an approval card."""
    monkeypatch.setattr("backend.processors.agent.approval_aliases", lambda: [])
    name = "documents__reviewer_queue"
    script = [([tool_use("queue", name, {"reviewer": "razor"})], "tool_use"), ([text("OK")], "end_turn")]
    runner, _, host = make_runner(tmp_path, script, {name: Risk.READ})
    runner.owner_resolver = lambda reviewer="": "razor" if reviewer == "razor" else ""
    run = Run("thr_reviewer_queue")
    await asyncio.wait_for(runner.execute(run, RunRequest(text="soy razor")), timeout=5)
    assert EventType.APPROVAL_REQUIRED not in types_of(run)
    assert host.calls == [(name, {"reviewer": "razor"})]


@pytest.mark.asyncio
async def test_named_reviewer_sees_only_their_queue(tmp_path, monkeypatch):
    """A verified Razor message loads Razor's queue and does not tell the model to use another session."""
    monkeypatch.setattr("backend.processors.agent.approval_aliases", lambda: ["julian", "razor"])
    script = [([text("Revisa estas propuestas.")], "end_turn")]
    runner, claude, host = make_runner(tmp_path, script, {"documents__reviewer_queue": Risk.READ})
    runner.owner_resolver = lambda reviewer="": "razor" if reviewer == "razor" else ""
    run = Run("thr_razor_queue")
    await asyncio.wait_for(runner.execute(run, RunRequest(text="Como razor, revisa lo que Julian aprobó.")), timeout=5)
    sent = claude.requests[0]["messages"][-1]["content"]
    assert "Verified reviewer: razor" in sent and "another session" in sent
    assert host.calls == [("documents__reviewer_queue", {"reviewer": "razor"})]
    thread = runner.threads.load(run.thread_id)
    assert thread["reviewer"] == "razor"
    assert thread["transcript"][0]["text"] == "Como razor, revisa lo que Julian aprobó."


@pytest.mark.asyncio
async def test_saved_reviewer_does_not_redirect_other_tasks(tmp_path, monkeypatch):
    """An unrelated follow-up in the same chat must not fetch or inject the reviewer queue."""
    monkeypatch.setattr("backend.processors.agent.approval_aliases", lambda: ["razor"])
    runner, brain, host = make_runner(tmp_path, [([text("OK")], "end_turn")], {})
    runner.owner_resolver = lambda reviewer="": reviewer
    thread = runner.threads.load("thr_other_task")
    thread["reviewer"] = "razor"
    runner.threads.save(thread)
    request = RunRequest(text="Play some music")
    await runner.execute(Run("thr_other_task"), request)
    assert brain.requests[0]["messages"][-1]["content"] == request.text
    assert not host.calls


@pytest.mark.asyncio
async def test_foundry_review_always_waits_for_owner_decision(tmp_path):
    """Approve for me cannot record a human reconciliation decision."""
    name = "documents__record_reconciliation_review"
    arguments = {"reconciliation_id": "saved-run", "case_id": "review-1", "decision": "reject", "reason": "Receipt differs."}
    script = [([tool_use("decision", name, arguments)], "tool_use"), ([text("Recorded.")], "end_turn")]
    runner, _claude, host = make_runner(tmp_path, script, {name: Risk.DESTRUCTIVE})
    run = Run("thr_review")
    task = asyncio.create_task(runner.execute(run, RunRequest(text="Reject review-1 because the receipt differs.", approve_for_me=True)))
    for _ in range(100):
        if run.approvals:
            break
        await asyncio.sleep(0.01)
    assert host.calls == []
    assert run.resolve_approval("decision", True, actor="reviewer")
    await task
    assert host.calls == [(name, {**arguments, "actor": "reviewer"})]


@pytest.mark.asyncio
async def test_crash_ends_with_error_and_done(tmp_path):
    """Any exception becomes an error event and the run still finishes."""
    runner, _claude, _host = make_runner(tmp_path, [], {})
    run = Run("thr_agent05")
    await runner.execute(run, RunRequest(text="hola"))
    assert run.state is RunState.FAILED
    assert types_of(run)[-2:] == [EventType.ERROR, EventType.DONE]


@pytest.mark.asyncio
async def test_empty_reply_after_a_tool_is_nudged_once_then_explained(tmp_path):
    """A reply with no content (seen live: IndexError after 5 run_command steps) asks the model to continue once;
    the nudge is never stored, and a second empty reply ends the run with a message instead of a crash."""
    script = [([tool_use("t9", "system__system_health", {})], "tool_use"), ([], "end_turn"), ([text("Listo, mejoré el texto.")], "end_turn")]
    runner, claude, _host = make_runner(tmp_path, script, {"system__system_health": Risk.READ})
    run = Run("thr_agent09")
    await runner.execute(run, RunRequest(text="mejora el documento"))
    assert run.state is RunState.DONE and claude.requests[2]["messages"][-1] == {"role": "user", "content": EMPTY_REPLY_NUDGE}
    saved = runner.threads.load("thr_agent09")
    assert EMPTY_REPLY_NUDGE not in str(saved["messages"]) and saved["transcript"][-1]["text"] == "Listo, mejoré el texto."
    script = [([tool_use("t10", "system__system_health", {})], "tool_use"), ([], "end_turn"), ([], "end_turn")]
    runner, _claude, _host = make_runner(tmp_path, script, {"system__system_health": Risk.READ})
    run = Run("thr_agent10")
    await runner.execute(run, RunRequest(text="mejora el documento"))
    assert run.state is RunState.FAILED and types_of(run)[-1] is EventType.DONE
    assert any(event.type is EventType.ERROR and event.data.get("text") == tr("empty_reply") for event in run.events)


@pytest.mark.asyncio
async def test_model_choice_and_voice_rules_reach_the_brain(tmp_path):
    """The picked provider:model is used and voice turns add the spoken-reply rules."""
    runner, claude, _host = make_runner(tmp_path, [([text("Hola.")], "end_turn")], {})
    run = Run("thr_agent06")
    await runner.execute(run, RunRequest(text="hola", model="gemini:gemini-3.8-flash", voice=True))
    assert claude.providers == ["gemini"]
    assert claude.requests[0]["model"] == "gemini-3.8-flash"
    assert runner.threads.load("thr_agent06")["model"] == "gemini:gemini-3.8-flash"
    assert runner.threads.list()[0]["model"] == "gemini:gemini-3.8-flash"
    assert "Voice Input Detection" in claude.requests[0]["system"]


@pytest.mark.asyncio
async def test_failed_model_switches_once_to_the_fallback(tmp_path, monkeypatch):
    """A dropped connection mid-run moves the run to the fallback model with the same history; it does not fail."""
    monkeypatch.setenv("AUTOPILOT_FALLBACK_MODEL", "openai:gpt-4.1-mini")
    get_settings.cache_clear()
    script = [
        ([tool_use("t7", "system__system_health", {})], "tool_use"),
        BrainError("Gemini no respondió: Connection error."),
        ([text("Todo bien.")], "end_turn"),
    ]
    runner, claude, _host = make_runner(tmp_path, script, {"system__system_health": Risk.READ})
    run = Run("thr_agent07")
    await runner.execute(run, RunRequest(text="¿Cómo está mi equipo?"))
    assert run.state is RunState.DONE
    assert claude.providers == ["gemini", "openai"]
    assert claude.requests[2]["model"] == "gpt-4.1-mini" and claude.requests[2]["messages"] == claude.requests[1]["messages"]
    assert any(e.type is EventType.STATUS and e.data.get("fallback") for e in run.events)
    assert runner.threads.load("thr_agent07")["model"] == "openai:gpt-4.1-mini"


@pytest.mark.asyncio
async def test_fallback_failing_too_ends_the_run(tmp_path, monkeypatch):
    """The fallback is tried once; if it fails as well the run fails with the error."""
    monkeypatch.setenv("AUTOPILOT_FALLBACK_MODEL", "openai:gpt-4.1-mini")
    get_settings.cache_clear()
    runner, claude, _host = make_runner(tmp_path, [BrainError("Gemini caído"), BrainError("Azure caído")], {})
    run = Run("thr_agent08")
    await runner.execute(run, RunRequest(text="hola"))
    assert run.state is RunState.FAILED and claude.providers == ["gemini", "openai"]
    assert run.events[-2].type is EventType.ERROR and "Azure caído" in run.events[-2].data["text"]


def test_fallback_for_skips_empty_invalid_or_same_model():
    """No fallback when unset, unknown provider, or the run already uses it."""
    assert fallback_for("anthropic", "claude-sonnet-5-5", "") is None
    assert fallback_for("anthropic", "claude-sonnet-5-5", "mystery:model") is None
    assert fallback_for("openai", "gpt-4.1-mini", "openai:gpt-4.1-mini") is None
    assert fallback_for("anthropic", "claude-sonnet-5-5", "openai:gpt-4.1-mini") == ("openai", "gpt-4.1-mini")


def test_trim_history_starts_on_a_plain_user_turn():
    """Trimming never leaves an orphan tool_result at the start."""
    messages = [{"role": "user", "content": "q0"}]
    for index in range(40):
        messages.append({"role": "assistant", "content": [{"type": "tool_use"}]})
        messages.append({"role": "user", "content": [{"type": "tool_result"}]})
    messages.append({"role": "user", "content": "q1"})
    messages.append({"role": "assistant", "content": [{"type": "text", "text": "a"}]})
    trimmed = trim_history(messages, limit=10)
    assert trimmed[0] == {"role": "user", "content": "q1"}


@pytest.mark.asyncio
async def test_stop_in_batch_preserves_paired_history_and_allows_followup(tmp_path):
    """Keep the dispatched result, skip later writes and let the next turn use paired history."""
    name = "files__write"
    batch = [tool_use(key, name, {"name": key}) for key in ("first", "second")]
    runner, brain, host = make_runner(tmp_path, [(batch, "tool_use"), ([text("Follow-up")], "end_turn")], {name: Risk.WRITE})
    run = Run("thr_batch")
    dispatched = host.call

    async def stop_during_call(tool, arguments):
        """Simulate a stop while the first write is in progress."""
        run.cancel()
        return await dispatched(tool, arguments)

    host.call = stop_during_call
    await runner.execute(run, RunRequest(text="Two actions"))
    assert run.state is RunState.CANCELLED
    assert host.calls == [(name, {"name": "first"})]
    assert types_of(run)[-1] is EventType.DONE
    followup = Run(run.thread_id)
    await runner.execute(followup, RunRequest(text="What happened?"))
    assert followup.state is RunState.DONE
    results = brain.requests[-1]["messages"][-2]["content"]
    assert [(item["tool_use_id"], item["is_error"]) for item in results] == [("first", False), ("second", True)]


@pytest.mark.asyncio
async def test_cancel_during_response_ignores_late_reply(tmp_path):
    """A late model result must not turn cancellation into success."""
    runner, brain, host = make_runner(tmp_path, [([text("late")], "end_turn")], {})
    run = Run("thr_cancel")
    original = brain.step

    async def respond(*args):
        """Cancel before control returns to the agent."""
        run.cancel()
        return await original(*args)

    brain.step = respond
    await runner.execute(run, RunRequest(text="Stop soon"))
    assert run.state is RunState.CANCELLED and not host.calls
    assert EventType.ASSISTANT_TEXT not in types_of(run)
    assert run.events[-1].data["state"] == RunState.CANCELLED.value


@pytest.mark.asyncio
async def test_setup_failure_preserves_history_and_allows_recovery(tmp_path):
    """A malformed history terminates polling, preserves evidence and does not block other tasks."""
    runner, brain, _ = make_runner(tmp_path, [([text("ok")], "end_turn")], {})
    run = Run("thr_malformed")
    path = runner.threads.root / "thr_malformed.json"
    path.write_text("{}", encoding="utf-8")
    await runner.execute(run, RunRequest(text="Read"))
    assert run.state is RunState.FAILED and not brain.requests
    assert types_of(run) == [EventType.ERROR, EventType.DONE]
    assert path.read_text(encoding="utf-8") == "{}"
    healthy = Run("thr_healthy")
    await runner.execute(healthy, RunRequest(text="Read"))
    assert [item["id"] for item in runner.threads.list()] == [healthy.thread_id]


@pytest.mark.asyncio
async def test_failed_history_save_does_not_repeat_completed_action(tmp_path, monkeypatch):
    """Report the persistence failure independently of an already completed action."""
    name = "files__write"
    runner, _, host = make_runner(tmp_path, [([tool_use("one", name, {})], "tool_use"),
                                              ([text("saved")], "end_turn")], {name: Risk.WRITE})

    def disk_full(_thread):
        """Represent a full local disk."""
        raise OSError("disk full")

    monkeypatch.setattr(runner.threads, "save", disk_full)
    run = Run("thr_disk")
    await runner.execute(run, RunRequest(text="Save"))
    assert len(host.calls) == 1 and run.state is RunState.DONE
    assert types_of(run)[-2:] == [EventType.ERROR, EventType.DONE]
    assert run.events[-1].data["history_saved"] is False
