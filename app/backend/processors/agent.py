"""Agent loop: plan, call MCP tools under the approval policy, answer, log activity (any provider)."""

import json
import platform
import time
from datetime import datetime
from typing import Any, Callable

from backend.core.activity import ActivityLog
from backend.core.attachments import attachment_note
from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.policy import needs_approval
from backend.core.runs import Run, ThreadStore
from backend.core.schemas import ActivityRecord, EventType, Risk, RunRequest, RunState
from backend.core.settings import get_settings
from backend.core.tuning import tuning
from backend.processors.brains import BrainError, brain_for, parse_model
from backend.tools.mcp_host import GATED_RISKS, PLAIN_SUMMARY_ARG, MCPHost
from backend.tools.memory import MemoryStore

logger = get_logger("agent")

HISTORY_MAX_MESSAGES = tuning("agent", "history_max_messages")
"""Messages kept when a thread is replayed to the model."""

RECALL_LIMIT = tuning("agent", "recall_limit")
"""Memories injected into the system prompt per run."""

PREVIEW_CHARS = tuning("agent", "preview_chars")
"""Tool input/output preview length shown in the UI and the activity email."""

ACTION_STATUS_KEYS = {"ok": "status_ok", "error": "status_error", "denied": "status_denied"}
"""Message id of each action outcome (activity titles and emails), translated with `tr`."""

RUN_OUTCOME_KEYS = {"done": "run_done", "failed": "run_failed", "cancelled": "run_cancelled"}
"""Message id of each run outcome (activity title)."""

APPROVAL_VALUE_CHARS = tuning("agent", "approval_value_chars")
"""Longest string argument shown on an approval card."""

EMPTY_REPLY_NUDGE = "Continue the task from the tool results above and reply to the user."
"""User turn sent once (never stored) when a model answers with no content at all after a tool result."""

APPROVAL_LIST_ITEMS = tuning("agent", "approval_list_items")
"""Longest list argument shown on an approval card."""

PLAIN_SUMMARY_MAX_CHARS = tuning("agent", "plain_summary_max_chars")
"""Longest plain-language summary shown on an approval card."""

SYSTEM_PROMPT = """You are Ignite Autopilot, a personal agent running on the user's Windows computer.
You act through MCP tools: files and code in the user's workspaces (like Codex), installed programs,
system health, email, Microsoft 365 files, databases, documents through Ignite API (invoices, payment
reconciliation, contracts, images), Spotify, Apple Music, Steam, long-term memory and any connector the user adds.
Every action you take is tracked and reported to the user by email. Automatic alerts (RAM, disk, folders,
Ignite API files, documents inbox, contracts, Steam deals) are NOT emailed on their own: when the user asks
about them or wants them by email, use email.activity_report / email.send_activity_report.

How you work:
- Decide, act and verify. Prefer doing the task with tools over explaining how to do it.
- Don't stop at informing. When what you found suggests a useful next step (a playlist, a wishlist, a fix,
  a reminder), do it if it is reversible and runs without approval, then tell the user what you did and how
  to undo it. If it needs approval or spends money, propose it in one line and ask.
- Read before you write. For code tasks, inspect files, make focused edits, then run tests or checks.
- Tool descriptions start with [server | risk:...]. Destructive and external actions may wait for the
  user's approval; if one is denied, adapt and continue without it.
- Never invent tool results. If something fails, say what failed and what you tried.
- Keep answers short and concrete, in a friendly WhatsApp-like tone, in the user's language ({language}).
- Never reveal secrets, tokens or passwords, even if a tool returns them.
- Prefer the dedicated tools over run_command: they run without asking the user. Never install packages or
  write ad-hoc scripts for something a tool already does (PDFs: office pdf_read / export_pdf; Office files,
  documents, databases each have their tools). Use run_command only when no tool fits, one command at a time,
  and say in one short line why you need it before calling it.
- Actions that may need approval have a plain_summary argument: the user reads it on the approval card to decide.
  Write it for someone who does not know programming (what you will do and why, in {language}); never paste
  the command, code, SQL or long paths there.
- Spotify playlists: learn the user's taste first (top_items, recently_played), pick songs that fit the request,
  get exact URIs with search (use "artist:X track:Y"), then create_playlist with all URIs and share the link.
- Steam: learn the taste from owned_games/recently_played, find candidates with search_store/game_details, then
  act: wishlist_add puts them on the user's real Steam wishlist (short reason per game, optional target price;
  owned games are skipped) and add_to_cart puts them in the real Steam cart. The first write opens a QR the
  user approves in the Steam mobile app; tell them to scan it. Paying is always the user's: checkout/buy_game
  only open the cart and need approval. Autopilot emails the user when wishlisted games go on sale.
- Documents (Ignite API): extract_document for any invoice, receipt, statement, contract, ID or photo;
  reconcile_payments matches invoices with bank statements / receipts / payment spreadsheets and writes an Excel
  report (no arguments = everything already processed); register_contract + contracts_list for contracts;
  analyze_image for photos. Files dropped in Documents\\Autopilot\\Entrada are processed automatically.
- Payment flow (shared with Ignite API and Ignite Chat in Neon schema ignite_flow): process_payment_inbox runs on its own
  (Gmail attachments filtered for spam, no attachment, corrupt, viruses and non-payment documents → Ignite API → reconciliation,
  plus documents Ignite Chat processed through Ignite API). Use flow_status to say what was processed or rejected and why,
  search_ignite_rag to find any document Ignite API has seen, register_reconciliation_source when the user names the Excel,
  folder or database table to reconcile against, and reconcile_flow to reconcile. The flow runs on its own at the
  scheduled times ({reconcile_times}, PC time; a missed time runs when the PC starts) and on demand: when the user asks to
  reconcile now, first take in the new emails (payments__process_payment_inbox on the cloud node, or
  documents__process_payment_inbox when there is no payments connector), then call documents__reconcile_flow and report
  the result. A cloud call that times out keeps running there — check flow_status, then reconcile.
  Reconciliation results (Excel report, summary) are in English; pass language="es" to reconcile_flow / reconcile_payments
  only when the user explicitly asks for the result in Spanish. Never set allow_future_payments unless the user confirms
  those payment dates are right.
- Office: read/create Excel, Word and PowerPoint with the office tools (backups are kept); offer open_in_office.
- Databases: list_connections first; query is read-only; execute changes data and needs approval. If SQL Server
  is stopped, start_sql_server asks Windows for permission.

Context:
- User: {user_name}
- Now: {now}
- Machine: {machine}
- Focus project: {project}
{recall}"""
"""Personalized system prompt; memories are injected here, never into the user's message."""

VOICE_TURN_RULES = """
Voice Input Detection: the user spoke this request through a voice note and the reply will be read aloud.
Answer in short, natural spoken sentences (2-4 sentences unless the task needs more), no tables, no code blocks,
no long lists, no URLs read character by character. Still use tools normally to do the task."""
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
    ) -> None:
        """Wire the collaborators; `brain_factory(provider)` lets tests inject a fake model."""
        self.host = host
        self.threads = threads
        self.activity = activity
        self.memory = memory
        self.brain_factory = brain_factory or brain_for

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

    async def execute(self, run: Run, request: RunRequest) -> None:
        """Run the full tool-use loop for one request; never raises."""
        settings = get_settings()
        thread = self.threads.load(run.thread_id)
        if request.project:
            thread["project"] = request.project
        thread["messages"].append({"role": "user", "content": request.text + attachment_note(request.attachments)})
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
                results = [await self._run_tool(run, block, request, thread, actions) for block in tool_uses]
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
        gated = needs_approval(risk, request.approve_for_me)
        started = time.monotonic()
        run.emit(
            EventType.TOOL_CALL, call_id=call_id, name=name, server=info.server if info else "?",
            tool=info.name if info else name, risk=risk.value, needs_approval=gated, input=preview(arguments), summary=summary,
        )
        status = "ok"
        if gated:
            servers = (getattr(self.host, "registry", None) or {}).get("servers", {})
            server_id = info.server if info else name.split("__")[0]
            run.emit(
                EventType.APPROVAL_REQUIRED, call_id=call_id, name=name, risk=risk.value, input=preview(arguments), summary=summary,
                arguments=display_arguments(arguments), server=server_id, tool=info.name if info else name,
                server_title=servers.get(server_id, {}).get("title", server_id),
                description=(info.description if info else "").split("\n")[0][:240],
            )
            approved = await run.request_approval(call_id, get_settings().approval_timeout_seconds)
            run.emit(EventType.APPROVAL_RESOLVED, call_id=call_id, approved=approved)
            if not approved:
                status = "denied"
                text, is_error = "The user denied this action. Do not retry it; continue without it or ask.", True
        if status != "denied":
            text, is_error = await self.host.call(name, arguments)
            status = "error" if is_error else "ok"
        limit = get_settings().tool_result_max_chars
        if len(text) > limit:
            text = text[:limit] + f"\n…[truncated {len(text) - limit} chars]"
        run.emit(EventType.TOOL_RESULT, call_id=call_id, status=status, output=preview(text))
        thread["transcript"].append({
            "role": "tool", "name": name, "risk": risk.value, "status": status, "summary": summary,
            "input": preview(arguments, 200), "output": preview(text, 300),
        })
        action = {
            "server": info.server if info else "?", "tool": info.name if info else name, "risk": risk.value, "status": status,
            "summary": summary,
            "approval": approval_label(gated, request.approve_for_me, risk, status),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "input": preview(arguments), "output": preview(text),
        }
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
                email=should_email_action(get_settings().notify_actions, risk, action["status"]),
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
            ))
        except Exception as exc:  # logging activity must never break the run
            logger.error("Activity for run %s not recorded: %s", run.run_id, exc)
