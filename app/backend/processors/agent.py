"""Agent loop: plan, call MCP tools under the approval policy, answer, log activity (any provider)."""

import asyncio
import json
import platform
import time
from datetime import datetime
from typing import Any, Callable

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import config_text, module_value
from backend.core.policy import needs_approval
from backend.core.schemas import ActivityRecord, EventType, Risk, RunRequest, RunState
from backend.core.settings import get_settings
from backend.integrations.activity import ActivityLog
from backend.integrations.notifier import email_request_excerpt, email_task_title, should_email_action
from backend.processes import registry
from backend.processors.attachments import attachment_note
from backend.processors.brains import BrainError, brain_for, parse_model
from backend.processors.runs import Run, ThreadStore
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

EMPTY_REPLY_NUDGE = config_text("prompts/shared/agent_empty_reply_nudge.md")
"""User turn sent once (never stored) when a model answers with no content at all after a tool result."""

APPROVAL_LIST_ITEMS = module_value("agent", "approval_list_items")
"""Longest list argument shown on an approval card."""

PLAIN_SUMMARY_MAX_CHARS = module_value("agent", "plain_summary_max_chars")
"""Longest plain-language summary shown on an approval card."""

OWNER_DECISION_TOOLS = frozenset(module_value("agent", "owner_decision_tools"))
"""Tools that always require an explicit owner approval."""

SYSTEM_PROMPT = config_text("prompts/shared/agent_system.md")
"""Personalized system prompt; memories are injected here, never into the user's message."""

VOICE_TURN_RULES = config_text("prompts/shared/agent_voice_turn.md")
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
            process_instructions=registry.instructions(),
            user_name=settings.profile.name or "the user",
            now=datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z"),
            machine=f"{platform.system()} {platform.release()} ({platform.node()})",
            project=request.project or "none (whole computer)",
            recall=await self._recall(request.text),
        )
        return prompt + VOICE_TURN_RULES if request.voice else prompt

    async def execute(self, run: Run, request: RunRequest) -> None:
        """Run the full tool-use loop for one request; never raises."""
        try:
            settings = get_settings()
            thread = self.threads.load(run.thread_id)
            if request.project:
                thread["project"] = request.project
            aliases = await asyncio.to_thread(approval_aliases) if self.owner_resolver and not request._from_mcp else []
            note = await registry.reviewer_note(self.host, self.owner_resolver, aliases, request, thread)
            thread["messages"].append({"role": "user", "content": request.text + attachment_note(request.attachments) + note})
            thread["transcript"].append({
                "role": "user", "text": request.text, "at": run.started_at.isoformat(), "voice": request.voice,
                "voice_id": request.voice_id, "voice_seconds": request.voice_seconds,
                "attachments": [item.model_dump() for item in request.attachments],
            })
        except Exception as exc:
            logger.exception("Run %s failed during setup", run.run_id)
            run.state = RunState.FAILED
            run.emit(EventType.ERROR, text=tr("internal_error", name=type(exc).__name__))
            run.emit(EventType.DONE, state=run.state.value)
            return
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
                    if run.cancelled:
                        break
                    fallback = fallback_for(provider, model, settings.fallback_model)
                    if fallback is None:
                        raise
                    logger.warning("Run %s: %s:%s failed (%s); switching to %s", run.run_id, provider, model, exc, settings.fallback_model)
                    provider, model = fallback
                    brain = self.brain_factory(provider)
                    thread["model"] = f"{provider}:{model}"
                    run.emit(EventType.STATUS, text="thinking", model=f"{provider}:{model}", fallback=True)
                    response = await brain.step(model, system, tools, history, settings.max_tokens)
                if run.cancelled:
                    break
                if not response.content:
                    logger.warning("Run %s step %d: empty reply (%s); asking the model to continue", run.run_id, step + 1, response.stop_reason)
                    response = await brain.step(model, system, tools, history + [{"role": "user", "content": EMPTY_REPLY_NUDGE}], settings.max_tokens)
                    if run.cancelled:
                        break
                    if not response.content:
                        run.state = RunState.FAILED
                        run.emit(EventType.ERROR, text=tr("empty_reply"))
                        return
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
                    if run.cancelled:
                        # Pair each unused tool ID so the provider can accept the next turn.
                        results.extend({"type": "tool_result", "tool_use_id": other["id"], "is_error": True,
                                        "content": "Cancelled before dispatch."} for other in tool_uses[index:])
                        break
                    result = await self._run_tool(run, block, request, thread, actions)
                    results.append(result)
                    failure = registry.fatal_error(block["name"], result)
                    if failure:
                        message, skipped = failure
                        results.extend({"type": "tool_result", "tool_use_id": other["id"], "is_error": True,
                                        "content": skipped}
                                       for other in tool_uses[index + 1:])
                        thread["messages"].append({"role": "user", "content": results})
                        run.state = RunState.FAILED
                        run.emit(EventType.ERROR, text=message)
                        return
                thread["messages"].append({"role": "user", "content": results})
                logger.info("Run %s step %d: %d tool call(s)", run.run_id, step + 1, len(tool_uses))
            else:
                run.state = RunState.FAILED
                run.emit(EventType.ASSISTANT_TEXT, text=tr("max_steps", steps=settings.max_steps))
                return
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
            if run.cancelled:
                run.state = RunState.CANCELLED
            await self._finish(run, request, thread, actions, final_text)

    async def _run_tool(self, run: Run, block: dict[str, Any], request: RunRequest, thread: dict, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Apply the policy to one tool_use block, execute it, track it as an action and return its tool_result."""
        name, call_id = block["name"], block["id"]
        info = self.host.tool(name)
        risk = self.host.risk_of(name)
        arguments, summary = split_plain_summary(block.get("input") or {}, risk, info.input_schema if info else {})
        handler = registry.BY_TOOL.get(name)
        release = registry.prepare(name, arguments, request)
        if name in OWNER_DECISION_TOOLS:
            arguments.pop("actor", None)
        decision_tool = name in OWNER_DECISION_TOOLS and hasattr(handler, "apply_decision")
        redirect = request._from_mcp and decision_tool
        chat_decision = (
            self.owner_resolver is not None and not request._from_mcp
            and decision_tool
        )
        reviewer = str(arguments.get("reviewer") or "").strip()
        queue_lookup = registry.is_reviewer_queue(name)
        named_reviewer = self.owner_resolver is not None and not request._from_mcp and (chat_decision or queue_lookup)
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
            decision_data, text = handler.redirect(arguments)
            is_error = False
        elif named_reviewer:
            try:
                actor = await asyncio.to_thread(self.owner_resolver, reviewer)
            except (OSError, ValueError, ImportError) as exc:
                logger.warning("Desktop owner could not be resolved: %s", type(exc).__name__)
                actor = ""
            if not actor:
                status = "denied"
                text, is_error = tr("owner_required"), True
            elif queue_lookup:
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
                release_fields=handler.release_fields(arguments) if release and hasattr(handler, "release_fields") else {},
                server_title=servers.get(server_id, {}).get("title", server_id),
                description=(info.description if info else "").split("\n")[0][:240],
            )
            approved = await run.request_approval(call_id, get_settings().approval_timeout_seconds)
            run.emit(EventType.APPROVAL_RESOLVED, call_id=call_id, approved=approved)
            explicit = run.owner_decisions.get(call_id)
            if decision_tool and explicit and not run.cancelled:
                if handler.apply_decision(arguments, explicit, approved, release):
                    status = "rejecting"
            if (not approved and status != "rejecting") or run.cancelled:
                status = "denied"
                text, is_error = "The user denied this action. Do not retry it; continue without it or ask.", True
        if run.cancelled:
            status, text, is_error = "denied", "Cancelled before dispatch.", True
        if status not in ("denied", "redirected"):
            text, is_error = await self.host.call(name, arguments)
            status = "error" if is_error else "ok"
        fields = {}
        if handler and status == "ok":
            fields, decision_data = handler.interpret(text, arguments)
        limit = get_settings().tool_result_max_chars
        if len(text) > limit:
            text = text[:limit] + f"\n…[truncated {len(text) - limit} chars]"
        display = registry.visible_output(text) if handler else text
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
        action.update(fields)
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
                email=(not registry.suppress_summary(f"{action['server']}__{action['tool']}")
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
            run.emit(EventType.ERROR, text=tr("thread_save_failed"))
            run.history_saved = False
        run.emit(EventType.DONE, state=run.state.value, history_saved=run.history_saved)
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
            fields = registry.notification_fields(actions)
            use_case = registry.CASE_NAMES.get(fields["module"])
            await self.activity.record(ActivityRecord(
                kind="run", title=f"{outcome}: {request.text[:70]}", detail=detail,
                meta={"run_id": run.run_id, "thread_id": run.thread_id, "state": run.state.value, "actions": actions},
                run_notification=registry.notification(
                    state=run.state,
                    **fields,
                    task=email_task_title(request.text, use_case=use_case),
                    request=email_request_excerpt(request.text, use_case=use_case),
                    answer=final_text.strip() or tr("run_no_answer"),
                    actions=len(actions),
                    failed_actions=sum(action["status"] in ("error", "denied") for action in actions),
                ),
            ), email=not any(registry.suppress_summary(f"{a['server']}__{a['tool']}") for a in actions))
        except Exception as exc:  # logging activity must never break the run
            logger.error("Activity for run %s not recorded: %s", run.run_id, exc)
