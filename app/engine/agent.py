"""Agent loop: plan, call MCP tools under the approval policy, answer, log activity (any provider)."""

import json
import platform
from datetime import datetime
from typing import Any, Callable

from engine.activity import ActivityLog
from engine.brains import BrainError, brain_for, parse_model
from engine.logging_setup import get_logger
from engine.mcp_host import MCPHost
from engine.memory import MemoryStore
from engine.policy import needs_approval
from engine.runs import Run, ThreadStore
from engine.schemas import ActivityRecord, EventType, RunRequest, RunState
from engine.settings import get_settings

logger = get_logger("agent")

HISTORY_MAX_MESSAGES = 60
"""Messages kept when a thread is replayed to the model."""

RECALL_LIMIT = 4
"""Memories injected into the system prompt per run."""

PREVIEW_CHARS = 600
"""Tool input/output preview length shown in the UI and the activity email."""

SYSTEM_PROMPT = """You are Ignite Autopilot, a personal agent running on the user's Windows computer.
You act through MCP tools: files and code in the user's workspaces (like Codex), installed programs,
system health, email, databases, Spotify, long-term memory and any connector the user adds.

How you work:
- Decide, act and verify. Prefer doing the task with tools over explaining how to do it.
- Read before you write. For code tasks, inspect files, make focused edits, then run tests or checks.
- Tool descriptions start with [server | risk:...]. Destructive and external actions may wait for the
  user's approval; if one is denied, adapt and continue without it.
- Never invent tool results. If something fails, say what failed and what you tried.
- Keep answers short and concrete, in a friendly WhatsApp-like tone, in the user's language ({language}).
- Never reveal secrets, tokens or passwords, even if a tool returns them.
- Spotify playlists: learn the user's taste first (top_items, recently_played), pick songs that fit the request,
  get exact URIs with search (use "artist:X track:Y"), then create_playlist with all URIs and share the link.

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


def preview(value: Any, limit: int = PREVIEW_CHARS) -> str:
    """Return a short single-string preview of a tool input or output."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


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
        thread["messages"].append({"role": "user", "content": request.text})
        thread["transcript"].append({
            "role": "user", "text": request.text, "at": run.started_at.isoformat(), "voice": request.voice,
            "voice_id": request.voice_id, "voice_seconds": request.voice_seconds,
        })
        tools_used: list[str] = []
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
                response = await brain.step(model, system, tools, trim_history(thread["messages"]), settings.max_tokens)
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
                results = [await self._run_tool(run, block, request.approve_for_me, thread, tools_used) for block in tool_uses]
                thread["messages"].append({"role": "user", "content": results})
                logger.info("Run %s step %d: %d tool call(s)", run.run_id, step + 1, len(tool_uses))
            else:
                run.emit(EventType.ASSISTANT_TEXT, text=f"Me detuve tras {settings.max_steps} pasos. Dime si continúo.")
            if run.state != RunState.CANCELLED:
                run.state = RunState.DONE
        except BrainError as exc:
            logger.error("Model call failed in run %s: %s", run.run_id, exc)
            run.state = RunState.FAILED
            run.emit(EventType.ERROR, text=str(exc))
        except Exception as exc:  # the run must always end with an event, whatever broke
            logger.exception("Run %s crashed", run.run_id)
            run.state = RunState.FAILED
            run.emit(EventType.ERROR, text=f"Error interno: {type(exc).__name__}")
        finally:
            await self._finish(run, request, thread, tools_used, final_text)

    async def _run_tool(self, run: Run, block: dict[str, Any], approve_for_me: bool, thread: dict, tools_used: list[str]) -> dict[str, Any]:
        """Apply the policy to one tool_use block, execute it and return its tool_result."""
        name, call_id, arguments = block["name"], block["id"], block.get("input") or {}
        info = self.host.tool(name)
        risk = self.host.risk_of(name)
        gated = needs_approval(risk, approve_for_me)
        run.emit(
            EventType.TOOL_CALL, call_id=call_id, name=name, server=info.server if info else "?",
            tool=info.name if info else name, risk=risk.value, needs_approval=gated, input=preview(arguments),
        )
        status = "ok"
        if gated:
            run.emit(EventType.APPROVAL_REQUIRED, call_id=call_id, name=name, risk=risk.value, input=preview(arguments))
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
        tools_used.append(f"{name} ({status})")
        run.emit(EventType.TOOL_RESULT, call_id=call_id, status=status, output=preview(text))
        thread["transcript"].append({
            "role": "tool", "name": name, "risk": risk.value, "status": status,
            "input": preview(arguments, 200), "output": preview(text, 300),
        })
        return {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": is_error}

    async def _finish(self, run: Run, request: RunRequest, thread: dict, tools_used: list[str], final_text: str) -> None:
        """Persist the thread, close the run and log the activity."""
        try:
            self.threads.save(thread)
        except (OSError, ValueError) as exc:
            logger.error("Thread %s not saved: %s", run.thread_id, exc)
        run.emit(EventType.DONE, state=run.state.value)
        if self.activity is None:
            return
        outcome = {"done": "Completada", "failed": "Falló", "cancelled": "Cancelada"}.get(run.state.value, run.state.value)
        detail = (
            f"Instrucción: {request.text}\n\n"
            f"Herramientas: {', '.join(tools_used) or 'ninguna'}\n\n"
            f"Respuesta: {final_text[:1500] or '(sin respuesta)'}"
        )
        try:
            await self.activity.record(ActivityRecord(
                kind="run", title=f"{outcome}: {request.text[:70]}", detail=detail,
                meta={"run_id": run.run_id, "thread_id": run.thread_id, "tools": tools_used},
            ))
        except Exception as exc:  # logging activity must never break the run
            logger.error("Activity for run %s not recorded: %s", run.run_id, exc)
