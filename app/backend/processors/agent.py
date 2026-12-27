"""Agent loop: plan, call MCP tools under the approval policy, answer, log activity (any provider)."""

import asyncio
import json
import platform
import re
import time
import uuid
from datetime import datetime
from textwrap import shorten
from typing import Any, Callable

from backend.core.activity import ActivityLog
from backend.core.attachments import attachment_note
from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import config_text, module_value
from backend.core.policy import needs_approval
from backend.core.runs import Run, ThreadStore
from backend.core.schemas import ActivityRecord, EventType, Risk, RunNotification, RunRequest, RunState, process_reference
from backend.core.settings import get_settings
from backend.integrations.notifier import (
    extract_azure_mirror_status,
    extract_batch_id,
    extract_document_lines,
    extract_pending_steps,
    extract_reconciliation_review_notice,
    extract_reconciliation_summary,
    extract_report_paths,
)
from backend.processors.brains import BrainError, brain_for, parse_model
from backend.tools.mcp_gateway import approval_aliases
from backend.tools.mcp_host import GATED_RISKS, PLAIN_SUMMARY_ARG, MCPHost
from backend.tools.memory import MemoryStore

logger = get_logger("agent")

HISTORY_MAX_MESSAGES = module_value("agent", "history_max_messages")
"""Messages kept when a thread is replayed to the model."""

RECALL_LIMIT = module_value("agent", "recall_limit")
"""Memories injected into the system prompt per run."""

PREVIEW_CHARS = module_value("agent", "preview_chars")
"""Tool input/output preview length shown in the UI and the activity email."""

ACTION_STATUS_KEYS = {"ok": "status_ok", "error": "status_error", "denied": "status_denied"}
"""Message id of each action outcome (activity titles and emails), translated with `tr`."""

RUN_OUTCOME_KEYS = {"done": "run_done", "failed": "run_failed", "cancelled": "run_cancelled"}
"""Message id of each run outcome (activity title)."""

APPROVAL_VALUE_CHARS = module_value("agent", "approval_value_chars")
"""Longest string argument shown on an approval card."""

EMPTY_REPLY_NUDGE = config_text("prompts/agent_empty_reply_nudge.md")
"""User turn sent once (never stored) when a model answers with no content at all after a tool result."""

APPROVAL_LIST_ITEMS = module_value("agent", "approval_list_items")
"""Longest list argument shown on an approval card."""

PLAIN_SUMMARY_MAX_CHARS = module_value("agent", "plain_summary_max_chars")
"""Longest plain-language summary shown on an approval card."""

EMAIL_TASK_TITLE_CHARS = module_value("agent", "email_task_title_chars")
"""Longest task title that can be included in the notification subject."""

EMAIL_REQUEST_CHARS = module_value("agent", "email_request_chars")
"""Longest natural-language request excerpt included in an email."""

OWNER_DECISION_TOOLS = frozenset(module_value("agent", "owner_decision_tools"))
"""Tools that always require an explicit owner approval."""

TEST_DECISION_TOOL = module_value("agent", "test_decision_tool")
"""Only this operation maps an explicit denial of release to a business rejection."""

REVIEWER_QUEUE_TOOL = module_value("agent", "reviewer_queue_tool")
"""Read tool that lists the waiting reconciliations for the user identified in the desktop chat."""

REVIEWER_CHAT = re.compile(module_value("agent", "reviewer_chat_pattern"), re.IGNORECASE)
"""Chat text that starts a reconciliation review and must name the person who is deciding."""

REVIEWER_PREFIXES = tuple(module_value("agent", "reviewer_prefixes"))
"""Words that introduce the person who is identifying, as in 'como razor'."""


def mentioned_reviewer(text: str, aliases: list[str]) -> str:
    """Return the enrolled alias who is identifying, even if the other person's name is also mentioned."""
    prefixes = "|".join(re.escape(prefix) for prefix in REVIEWER_PREFIXES)
    identified = [alias for alias in aliases if re.search(
        rf"(?<![A-Za-z0-9_])(?:{prefixes})\s+{re.escape(alias)}(?![A-Za-z0-9_])", text, re.IGNORECASE)]
    if len(identified) == 1:
        return identified[0]
    found = [alias for alias in aliases if re.search(
        rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])", text, re.IGNORECASE)]
    return found[0] if len(found) == 1 else ""

RECONCILIATION_TOOLS = frozenset(module_value("notifier", "reconciliation_tools"))
"""Tool names that select the reconciliation run-email module."""

RECONCILIATION_EMAIL_MODULE = module_value("notifier", "reconciliation_module")
"""RunNotification.module value for payment-reconciliation emails."""

DEFAULT_EMAIL_MODULE = module_value("notifier", "default_email_module")
"""RunNotification.module value for non-reconciliation Autopilot runs."""

SYSTEM_PROMPT = config_text("prompts/agent_system.md")
"""Personalized system prompt; memories are injected here, never into the user's message."""

VOICE_TURN_RULES = config_text("prompts/agent_voice_turn.md")
"""Extra rules for voice turns (same contract as Ignite Chat's VOICE_TURN_LABEL)."""


def trim_history(messages: list[dict[str, Any]], limit: int = HISTORY_MAX_MESSAGES) -> list[dict[str, Any]]:
    """Keep the newest messages, starting at a plain user turn (never an orphan tool_result)."""
    if len(messages) <= limit:
        return messages
    tail = messages[-limit:]
    for index, message in enumerate(tail):
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            return tail[index:]
    return tail[-1:]


def fallback_for(provider: str, model: str, spec: str) -> tuple[str, str] | None:
    """(provider, model) to switch to after the current model failed, or None (no fallback set, invalid, or already on it)."""
    if not spec:
        return None
    try:
        fallback = parse_model(spec)
    except BrainError as exc:
        logger.warning("Ignoring fallback model %r: %s", spec, exc)
        return None
    return None if fallback == (provider, model) else fallback


def preview(value: Any, limit: int = PREVIEW_CHARS) -> str:
    """Return a short single-string preview of a tool input or output."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def email_task_title(instruction: str) -> str:
    """Use a short introductory sentence when it contains no obvious technical arguments."""
    first = re.split(r"[\n\r]|(?<=[.!?])\s+", instruction.strip(), maxsplit=1)[0].rstrip(".")
    if len(first) > EMAIL_TASK_TITLE_CHARS or re.search(r"__|[\\{}=]", first):
        return ""
    return first


def email_request_excerpt(instruction: str) -> str:
    """Summarize a natural request while keeping inline tool arguments in activity."""
    prefix = re.split(r"\s+(?:[A-Za-z]:[\\/]|[\w]+__\w+|[\w]+\s*=)", instruction, maxsplit=1)[0]
    if re.search(r"__|[\\{}=]", prefix):
        return email_task_title(prefix)
    return shorten(prefix.replace("`", ""), width=EMAIL_REQUEST_CHARS, placeholder="…")


def display_arguments(arguments: Any, limit: int = APPROVAL_VALUE_CHARS) -> Any:
    """Arguments for the approval card: same structure, long strings and lists shortened."""
    if isinstance(arguments, dict):
        return {str(key): display_arguments(value, limit) for key, value in arguments.items()}
    if isinstance(arguments, list):
        items = [display_arguments(value, limit) for value in arguments[:APPROVAL_LIST_ITEMS]]
        return items + ([tr("more_items", count=len(arguments) - APPROVAL_LIST_ITEMS)] if len(arguments) > APPROVAL_LIST_ITEMS else [])
    if isinstance(arguments, str) and len(arguments) > limit:
        return arguments[:limit] + "…"
    return arguments


def split_plain_summary(arguments: dict[str, Any], risk: Risk, schema: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """(arguments for the MCP server, plain-language summary for the user) of one tool call.

    The host adds `plain_summary` to approval-gated tools; it is removed here unless the tool declares that name itself."""
    if risk not in GATED_RISKS or PLAIN_SUMMARY_ARG in (schema.get("properties") or {}):
        return arguments, ""
    clean = dict(arguments)
    summary = " ".join(str(clean.pop(PLAIN_SUMMARY_ARG, "") or "").split())
    return clean, summary[:PLAIN_SUMMARY_MAX_CHARS]


def approval_label(gated: bool, approve_for_me: bool, risk: Risk, status: str) -> str:
    """Describe how an action was authorized: automatic, by the user, by 'Aprobar por mí', or denied."""
    if status == "redirected":
        return tr("decision_pending")
    if status == "denied":
        return tr("approval_denied")
    if gated:
        return tr("approval_user")
    if approve_for_me and risk in (Risk.DESTRUCTIVE, Risk.EXTERNAL):
        return tr("approval_for_me")
    return tr("approval_auto")


def status_label(status: str) -> str:
    """Translated label of an action outcome ('ok' → 'done' / 'hecho')."""
    return tr(ACTION_STATUS_KEYS[status]) if status in ACTION_STATUS_KEYS else status


def should_email_action(mode: str, risk: Risk, status: str) -> bool:
    """Per-action email policy: 'all', 'none', or 'changes' (anything but a successful read)."""
    if mode == "all":
        return True
    if mode == "none":
        return False
    return risk is not Risk.READ or status != "ok"


def action_line(index: int, action: dict[str, Any]) -> str:
    """One line of the run summary: '3. [write] steam · wishlist_add — hecho (automática, 1.2 s)'."""
    return (
        f"{index}. [{action['risk']}] {action['server']} · {action['tool']} — "
        f"{status_label(action['status'])} ({action['approval']}, {action['duration_ms'] / 1000:.1f} s)"
    )


class AgentRunner:
    """Executes runs against Claude with the MCP host's tools."""

    def __init__(
        self,
        host: MCPHost,
        threads: ThreadStore,
        activity: ActivityLog | None = None,
        memory: MemoryStore | None = None,
        brain_factory: Callable[[str], Any] | None = None,
        owner_resolver: Callable[..., str] | None = None,
    ) -> None:
        """Wire the collaborators; `brain_factory(provider)` lets tests inject a fake model."""
        self.host = host
        self.threads = threads
        self.activity = activity
        self.memory = memory
        self.brain_factory = brain_factory or brain_for
        self.owner_resolver = owner_resolver

    async def _recall(self, text: str) -> str:
        """Return a system-prompt block with relevant memories ('' when unavailable)."""
        if self.memory is None or not self.memory.enabled:
            return ""
        try:
            hits = await self.memory.search(text, limit=RECALL_LIMIT)
        except RuntimeError as exc:
            logger.warning("Memory recall skipped: %s", exc)
            return ""
        if not hits:
            return ""
        lines = [f"- ({hit['kind']}, {hit['created_at'][:10]}) {hit['title']}: {hit['content'][:400]}" for hit in hits]
        return "Relevant memories (may be outdated):\n" + "\n".join(lines)

    async def _system_prompt(self, request: RunRequest) -> str:
        """Build the personalized system prompt for one run."""
        settings = get_settings()
        prompt = SYSTEM_PROMPT.format(
            language=settings.profile.language,
            reconcile_times=", ".join(settings.reconcile_times) or "none",
            user_name=settings.profile.name or "the user",
            now=datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z"),
            machine=f"{platform.system()} {platform.release()} ({platform.node()})",
            project=request.project or "none (whole computer)",
            recall=await self._recall(request.text),
        )
        return prompt + VOICE_TURN_RULES if request.voice else prompt

    async def _reviewer_note(self, request: RunRequest, thread: dict) -> str:
        """Attach the verified reviewer's queue for the model. The chat transcript stays the user's words."""
        if request._from_mcp or self.owner_resolver is None:
            return ""
        aliases = await asyncio.to_thread(approval_aliases)
        mentioned = mentioned_reviewer(request.text, aliases)
        if not mentioned and not REVIEWER_CHAT.search(request.text):
            return ""
        reviewer = mentioned or str(thread.get("reviewer") or "")
        if not reviewer:
            return "\n\nAsk which enrolled user is reviewing before discussing a reconciliation decision."
        try:
            actor = await asyncio.to_thread(self.owner_resolver, reviewer)
        except (OSError, ValueError, ImportError) as exc:
            logger.warning("Desktop reviewer could not be resolved: %s", type(exc).__name__)
            actor = ""
        if not actor:
            thread.pop("reviewer", None)
            return "\n\n" + tr("reviewer_unverified", reviewer=reviewer)
        thread["reviewer"] = actor
        try:
            queue, failed = await self.host.call(REVIEWER_QUEUE_TOOL, {"reviewer": actor})
        except (OSError, RuntimeError, TimeoutError) as exc:
            logger.warning("Reviewer queue unavailable: %s", type(exc).__name__)
            return f"\n\nVerified reviewer: {actor}. The waiting proposals could not be loaded."
        if failed:
            return f"\n\nVerified reviewer: {actor}. The waiting proposals could not be loaded."
        return (
            f"\n\nVerified reviewer: {actor}. This is the same Ignite chat. Do not say another session is required.\n"
            f"Show only this person's proposals. If the message approves or rejects, record that decision for the proposals they named.\n"
            f"{queue}"
        )

    async def execute(self, run: Run, request: RunRequest) -> None:
        """Run the full tool-use loop for one request; never raises."""
        settings = get_settings()
        thread = self.threads.load(run.thread_id)
        if request.project:
            thread["project"] = request.project
        note = await self._reviewer_note(request, thread)
        thread["messages"].append({"role": "user", "content": request.text + attachment_note(request.attachments) + note})
        thread["transcript"].append({
            "role": "user", "text": request.text, "at": run.started_at.isoformat(), "voice": request.voice,
            "voice_id": request.voice_id, "voice_seconds": request.voice_seconds,
            "attachments": [item.model_dump() for item in request.attachments],
        })
        actions: list[dict[str, Any]] = []
        final_text = ""
        try:
            provider, model = parse_model(request.model or settings.model)
            thread["model"] = f"{provider}:{model}"
            brain = self.brain_factory(provider)
            system = await self._system_prompt(request)
            tools = self.host.claude_tools()
            run.emit(EventType.STATUS, text="thinking", model=f"{provider}:{model}")
            logger.info("Run %s uses %s:%s", run.run_id, provider, model)
            for step in range(settings.max_steps):
                if run.cancelled:
                    run.state = RunState.CANCELLED
                    break
                history = trim_history(thread["messages"])
                try:
                    response = await brain.step(model, system, tools, history, settings.max_tokens)
                except BrainError as exc:
                    fallback = fallback_for(provider, model, settings.fallback_model)
                    if fallback is None:
                        raise
                    logger.warning("Run %s: %s:%s failed (%s); switching to %s", run.run_id, provider, model, exc, settings.fallback_model)
                    provider, model = fallback
                    brain = self.brain_factory(provider)
                    thread["model"] = f"{provider}:{model}"
                    run.emit(EventType.STATUS, text="thinking", model=f"{provider}:{model}", fallback=True)
                    response = await brain.step(model, system, tools, history, settings.max_tokens)
                if not response.content:
                    logger.warning("Run %s step %d: empty reply (%s); asking the model to continue", run.run_id, step + 1, response.stop_reason)
                    response = await brain.step(model, system, tools, history + [{"role": "user", "content": EMPTY_REPLY_NUDGE}], settings.max_tokens)
                    if not response.content:
                        run.emit(EventType.ASSISTANT_TEXT, text=tr("empty_reply"))
                        break
                content = response.content
                thread["messages"].append({"role": "assistant", "content": content})
                for block in content:
                    if block.get("type") == "text" and block.get("text", "").strip():
                        final_text = block["text"]
                        run.emit(EventType.ASSISTANT_TEXT, text=block["text"])
                        thread["transcript"].append({"role": "assistant", "text": block["text"]})
                tool_uses = [block for block in content if block.get("type") == "tool_use"]
                if response.stop_reason != "tool_use" or not tool_uses:
                    break
                results = []
                for index, block in enumerate(tool_uses):
                    result = await self._run_tool(run, block, request, thread, actions)
                    results.append(result)
                    if (block["name"] == "documents__reconcile_payments" and result["is_error"]
                            and "AUTOPILOT_DBT_UNAVAILABLE=true" in result["content"]):
                        # Close every tool id in the history without repeating paid extraction.
                        results.extend({"type": "tool_result", "tool_use_id": other["id"], "is_error": True,
                                        "content": "Skipped because dbt needs repair."}
                                       for other in tool_uses[index + 1:])
                        thread["messages"].append({"role": "user", "content": results})
                        run.state = RunState.FAILED
                        run.emit(EventType.ERROR, text=result["content"].replace("AUTOPILOT_DBT_UNAVAILABLE=true", "").strip())
                        return
                thread["messages"].append({"role": "user", "content": results})
                logger.info("Run %s step %d: %d tool call(s)", run.run_id, step + 1, len(tool_uses))
            else:
                run.emit(EventType.ASSISTANT_TEXT, text=tr("max_steps", steps=settings.max_steps))
            if run.state != RunState.CANCELLED:
                run.state = RunState.DONE
        except BrainError as exc:
            logger.error("Model call failed in run %s: %s", run.run_id, exc)
            run.state = RunState.FAILED
            run.emit(EventType.ERROR, text=str(exc))
        except Exception as exc:  # the run must always end with an event, whatever broke
            logger.exception("Run %s crashed", run.run_id)
            run.state = RunState.FAILED
            run.emit(EventType.ERROR, text=tr("internal_error", name=type(exc).__name__))
        finally:
            await self._finish(run, request, thread, actions, final_text)

    async def _run_tool(self, run: Run, block: dict[str, Any], request: RunRequest, thread: dict, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Apply the policy to one tool_use block, execute it, track it as an action and return its tool_result."""
        name, call_id = block["name"], block["id"]
        info = self.host.tool(name)
        risk = self.host.risk_of(name)
        arguments, summary = split_plain_summary(block.get("input") or {}, risk, info.input_schema if info else {})
        if name in ("documents__reconcile_payments", "documents__reconcile_flow", "documents__process_payment_inbox",
                    "payments__process_payment_inbox"):
            arguments.pop("scheduled", None)
            arguments["initiator"] = request._initiator
        if name in OWNER_DECISION_TOOLS:
            arguments.pop("actor", None)
        release = name in (TEST_DECISION_TOOL, "documents__decide_reconciliation") and arguments.get("decision") == "approve"
        redirect = request._from_mcp and name in OWNER_DECISION_TOOLS and name in RECONCILIATION_TOOLS
        chat_decision = (
            self.owner_resolver is not None and not request._from_mcp
            and name in OWNER_DECISION_TOOLS and name in RECONCILIATION_TOOLS
        )
        reviewer = str(arguments.get("reviewer") or "").strip()
        named_reviewer = self.owner_resolver is not None and not request._from_mcp and (chat_decision or name == REVIEWER_QUEUE_TOOL)
        gated = not redirect and not chat_decision and (name in OWNER_DECISION_TOOLS or needs_approval(risk, request.approve_for_me))
        started = time.monotonic()
        run.emit(
            EventType.TOOL_CALL, call_id=call_id, name=name, server=info.server if info else "?",
            tool=info.name if info else name, risk=risk.value, needs_approval=gated, input=preview(arguments), summary=summary,
        )
        status = "ok"
        approved = False
        decision_data = {}
        if redirect:
            # Free-form task text never authorizes a decision. Return control to the authenticated client.
            status = "redirected"
            decision_data["decision_redirect"] = {
                "reconciliation_id": arguments.get("run_id") or arguments.get("reconciliation_id"),
                "next_tool": "reconciliation_status", "decision_tool": "decide_task",
            }
            text, is_error = (
                "The proposal still requires an authenticated decision. The calling chat must check reconciliation_status "
                "and use decide_task for the exact proposal the owner selected. Do not retry this tool, start another task, "
                "ask for a second confirmation or claim that a decision was saved.", False
            )
        elif named_reviewer:
            try:
                actor = await asyncio.to_thread(self.owner_resolver, reviewer)
            except (OSError, ValueError, ImportError) as exc:
                logger.warning("Desktop owner could not be resolved: %s", type(exc).__name__)
                actor = ""
            if not actor:
                status = "denied"
                text, is_error = tr("owner_required"), True
            elif name == REVIEWER_QUEUE_TOOL:
                arguments["reviewer"] = actor
            else:
                arguments.pop("reviewer", None)
                arguments["actor"] = actor
        elif gated:
            servers = (getattr(self.host, "registry", None) or {}).get("servers", {})
            server_id = info.server if info else name.split("__")[0]
            run.emit(
                EventType.APPROVAL_REQUIRED, call_id=call_id, name=name, risk=risk.value, input=preview(arguments), summary=summary,
                arguments=display_arguments(arguments), server=server_id, tool=info.name if info else name,
                proposal_release=release,
                server_title=servers.get(server_id, {}).get("title", server_id),
                description=(info.description if info else "").split("\n")[0][:240],
            )
            approved = await run.request_approval(call_id, get_settings().approval_timeout_seconds)
            run.emit(EventType.APPROVAL_RESOLVED, call_id=call_id, approved=approved)
            explicit = run.owner_decisions.get(call_id)
            if name in OWNER_DECISION_TOOLS and name in RECONCILIATION_TOOLS and explicit and not run.cancelled:
                actor, reason = explicit
                arguments["actor"] = actor
                if approved and reason:
                    arguments["reason"] = reason
                if release and not approved:
                    arguments["decision"] = "reject"
                    arguments["reason"] = reason or tr("owner_rejected")
                    status = "rejecting"
            if (not approved and status != "rejecting") or run.cancelled:
                status = "denied"
                text, is_error = "The user denied this action. Do not retry it; continue without it or ask.", True
        if status not in ("denied", "redirected"):
            text, is_error = await self.host.call(name, arguments)
            status = "error" if is_error else "ok"
        report_paths = extract_report_paths(text) if status == "ok" else []
        report_summary = extract_reconciliation_summary(text) if status == "ok" else None
        report_documents = extract_document_lines(text) if status == "ok" else []
        report_batch_id = extract_batch_id(text, report_paths) if status == "ok" else ""
        azure_mirror = extract_azure_mirror_status(text) if status == "ok" and name in RECONCILIATION_TOOLS else ""
        pending_steps = extract_pending_steps(text) if status == "ok" and name in RECONCILIATION_TOOLS else []
        review_notice = extract_reconciliation_review_notice(text) if status == "ok" and name in RECONCILIATION_TOOLS else ""
        if status == "ok" and name in RECONCILIATION_TOOLS and "AUTOPILOT_AWAITING_APPROVAL=true" in text:
            markers = dict(line.split("=", 1) for line in text.splitlines() if line.startswith("AUTOPILOT_") and "=" in line)
            try:
                reference = str(uuid.UUID(markers["AUTOPILOT_RECONCILIATION_ID"]))
                approval = str(uuid.UUID(markers["AUTOPILOT_APPROVAL_CALL"]))
                decision_data = {"pending_decision": {"run_id": f"proposal_{reference}", "call_id": approval},
                                 "next_tool": "decide_task", "process_hash": process_reference(reference),
                                 "proposal_summary": report_summary[0] if report_summary else ""}
            except (KeyError, ValueError):
                logger.info("Resolve the saved proposal through reconciliation status")
        limit = get_settings().tool_result_max_chars
        if len(text) > limit:
            text = text[:limit] + f"\n…[truncated {len(text) - limit} chars]"
        display = text
        if name in RECONCILIATION_TOOLS:
            display = "\n".join(line for line in text.splitlines() if not line.startswith("AUTOPILOT_"))
        run.emit(EventType.TOOL_RESULT, call_id=call_id, status=status, output=preview(display), **decision_data)
        thread["transcript"].append({
            "role": "tool", "name": name, "risk": risk.value, "status": status, "summary": summary,
            "input": preview(arguments, 200), "output": preview(display, 300),
        })
        action = {
            "server": info.server if info else "?", "tool": info.name if info else name, "risk": risk.value, "status": status,
            "summary": summary,
            "approval": approval_label(gated, request.approve_for_me, risk, "denied" if gated and not approved else status),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "input": preview(arguments), "output": preview(display),
        }
        if status == "ok" and name in RECONCILIATION_TOOLS:
            action["email_module"] = RECONCILIATION_EMAIL_MODULE
            action["azure_mirror"] = azure_mirror
            action["pending_steps"] = pending_steps
            action["review_notice"] = review_notice
            language = arguments.get("language")
            if language in ("en", "es"):
                action["report_language"] = language
            if report_paths:
                action["report_paths"] = report_paths
            if report_summary is not None:
                action["report_summary"], action["report_metrics"] = report_summary
            if report_documents:
                action["report_documents"] = report_documents
            if report_batch_id:
                action["report_batch_id"] = report_batch_id
        actions.append(action)
        await self._track_action(run, request, action, risk)
        return {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": is_error}

    async def _track_action(self, run: Run, request: RunRequest, action: dict[str, Any], risk: Risk) -> None:
        """Record one action in the activity log and email it per `notify_actions` (never raises)."""
        if self.activity is None:
            return
        detail = tr(
            "action_detail", task=request.text[:300], server=action["server"], tool=action["tool"], risk=action["risk"],
            approval=action["approval"], status=status_label(action["status"]), seconds=action["duration_ms"] / 1000,
            input=action["input"], output=action["output"],
        )
        try:
            await self.activity.record(
                ActivityRecord(
                    kind="action",
                    title=f"{action.get('summary') or action['server'] + ' · ' + action['tool']} — {status_label(action['status'])}",
                    detail=detail,
                    meta={"run_id": run.run_id, "thread_id": run.thread_id, **action},
                ),
                email=(f"{action['server']}__{action['tool']}" not in RECONCILIATION_TOOLS
                       and should_email_action(get_settings().notify_actions, risk, action["status"])),
                remember=False,
            )
        except Exception as exc:  # tracking must never break the run
            logger.error("Action of run %s not recorded: %s", run.run_id, exc)

    async def _finish(self, run: Run, request: RunRequest, thread: dict, actions: list[dict[str, Any]], final_text: str) -> None:
        """Persist the thread, close the run and log the activity."""
        try:
            self.threads.save(thread)
        except (OSError, ValueError) as exc:
            logger.error("Thread %s not saved: %s", run.thread_id, exc)
        run.emit(EventType.DONE, state=run.state.value)
        if self.activity is None:
            return
        key = RUN_OUTCOME_KEYS.get(run.state.value)
        outcome = tr(key) if key else run.state.value
        changed = sum(1 for action in actions if action["risk"] != Risk.READ.value and action["status"] == "ok")
        lines = "\n".join(action_line(index, action) for index, action in enumerate(actions, 1)) or tr("run_none")
        attached = ", ".join(item.name or item.path for item in request.attachments)
        detail = tr(
            "run_detail", text=request.text, attached=tr("run_attached", names=attached) if attached else "",
            model=thread.get("model", ""), project=request.project or tr("run_whole_pc"),
            voice=tr("run_voice") if request.voice else "", for_me=tr("run_for_me") if request.approve_for_me else "",
            count=len(actions), changed=changed, lines=lines, answer=final_text[:1500] or tr("run_no_answer"),
        )
        try:
            await self.activity.record(ActivityRecord(
                kind="run", title=f"{outcome}: {request.text[:70]}", detail=detail,
                meta={"run_id": run.run_id, "thread_id": run.thread_id, "state": run.state.value, "actions": actions},
                run_notification=RunNotification(
                    state=run.state,
                    language=next((action["report_language"] for action in reversed(actions) if "report_language" in action), None),
                    module=next(
                        (
                            action["email_module"]
                            for action in reversed(actions)
                            if action.get("email_module") == RECONCILIATION_EMAIL_MODULE
                        ),
                        DEFAULT_EMAIL_MODULE,
                    ),
                    task=email_task_title(request.text),
                    request=email_request_excerpt(request.text),
                    answer=final_text.strip() or tr("run_no_answer"),
                    summary=next((action["report_summary"] for action in reversed(actions) if "report_summary" in action), ""),
                    metrics=next((action["report_metrics"] for action in reversed(actions) if "report_metrics" in action), {}),
                    azure_mirror=next((action["azure_mirror"] for action in reversed(actions) if "azure_mirror" in action), ""),
                    pending_steps=next((action["pending_steps"] for action in reversed(actions) if "pending_steps" in action), []),
                    review_notice=next((action["review_notice"] for action in reversed(actions) if action.get("review_notice")), ""),
                    documents=next((action["report_documents"] for action in reversed(actions) if "report_documents" in action), []),
                    batch_id=next((action["report_batch_id"] for action in reversed(actions) if action.get("report_batch_id")), ""),
                    actions=len(actions),
                    failed_actions=sum(action["status"] in ("error", "denied") for action in actions),
                    files=list(dict.fromkeys(
                        path for action in actions for path in action.get("report_paths", [])
                    )),
                ),
            ), email=not any(f"{a['server']}__{a['tool']}" in RECONCILIATION_TOOLS for a in actions))
        except Exception as exc:  # logging activity must never break the run
            logger.error("Activity for run %s not recorded: %s", run.run_id, exc)
