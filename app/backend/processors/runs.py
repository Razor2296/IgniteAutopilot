"""Runs (one agent execution) and threads (a conversation persisted on disk)."""

import asyncio
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.runtime import data_dir
from backend.core.schemas import EventType, RunEvent, RunState, RunSummary, utc_now

logger = get_logger("runs")

SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
"""Allowed shape of run and thread ids (they become file names)."""

EVENT_WAIT_SECONDS = module_value("runs", "event_wait_seconds")
"""Long-poll window of `wait_events`."""

FINISHED_RUN_LIMIT = module_value("runs", "finished_run_limit")
"""Number of terminal runs retained for late pollers, excluding active tasks."""

THREAD_TITLE_CHARS = module_value("runs", "thread_title_chars")
"""Length of the thread title derived from the first message."""


def new_id(prefix: str) -> str:
    """Return a random id such as `run_3f2a...`."""
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def is_safe_id(value: str) -> bool:
    """Return True when an id is safe to use in a file path."""
    return bool(SAFE_ID.match(value or ""))


class Run:
    """In-memory state of one agent run."""

    def __init__(self, thread_id: str) -> None:
        """Create a running run bound to a thread."""
        self.request_id = ""
        self.request_digest = ""
        self.run_id = new_id("run")
        self.thread_id = thread_id
        self.state = RunState.RUNNING
        self.started_at = utc_now()
        self.events: list[RunEvent] = []
        self.approvals: dict[str, asyncio.Future] = {}
        self.owner_decisions: dict[str, tuple[str, str]] = {}
        self._requested_calls: set[str] = set()
        self.history_saved: bool | None = None
        self.cancelled = False
        self._changed = asyncio.Event()

    def summary(self) -> RunSummary:
        """Return the public metadata of the run."""
        return RunSummary(run_id=self.run_id, thread_id=self.thread_id, state=self.state, started_at=self.started_at)

    def emit(self, event_type: EventType, **data: Any) -> RunEvent:
        """Append an event and wake every long-poll waiter."""
        event = RunEvent(seq=len(self.events), type=event_type, data=data)
        self.events.append(event)
        self._changed.set()
        self._changed = asyncio.Event()
        return event

    async def wait_events(self, after: int, timeout: float = EVENT_WAIT_SECONDS) -> list[RunEvent]:
        """Return events with `seq >= after`, waiting up to `timeout` for new ones."""
        if len(self.events) <= after and self.state in (RunState.RUNNING, RunState.WAITING_APPROVAL):
            waiter = self._changed
            try:
                await asyncio.wait_for(waiter.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logger.debug("Run %s: no new events within %.0fs (long poll)", self.run_id, timeout)
        return self.events[after:]

    async def request_approval(self, call_id: str, timeout: float) -> bool:
        """Block the run until the user approves or denies `call_id` (False on timeout)."""
        if self.cancelled or call_id in self._requested_calls:
            raise ValueError("Duplicate or cancelled approval request")
        self._requested_calls.add(call_id)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.approvals[call_id] = future
        self.state = RunState.WAITING_APPROVAL
        try:
            return bool(await asyncio.wait_for(future, timeout=timeout))
        except asyncio.TimeoutError:
            logger.warning("Approval %s timed out in run %s", call_id, self.run_id)
            return False
        finally:
            self.approvals.pop(call_id, None)
            if self.state == RunState.WAITING_APPROVAL:
                self.state = RunState.RUNNING

    def resolve_approval(self, call_id: str, approved: bool, *, actor: str = "desktop", reason: str = "") -> bool:
        """Answer a pending approval; False when nothing is waiting for it."""
        future = self.approvals.get(call_id)
        if self.cancelled or self.state != RunState.WAITING_APPROVAL or future is None or future.done():
            return False
        if call_id in self.owner_decisions or not isinstance(approved, bool):
            return False
        self.owner_decisions[call_id] = (actor, reason)
        future.set_result(approved)
        return True

    def cancel(self) -> None:
        """Flag the run as cancelled and deny every pending approval."""
        self.cancelled = True
        for future in self.approvals.values():
            if not future.done():
                future.set_result(False)


class RunStore:
    """Registry of live runs (process memory only)."""

    def __init__(self) -> None:
        """Start empty."""
        self._runs: dict[str, Run] = {}

    def create(self, thread_id: str) -> Run:
        """Create and register a run."""
        finished = [key for key, item in self._runs.items()
                    if item.state not in (RunState.RUNNING, RunState.WAITING_APPROVAL)]
        for key in finished[:max(0, len(finished) - FINISHED_RUN_LIMIT)]:
            del self._runs[key]
        run = Run(thread_id)
        self._runs[run.run_id] = run
        logger.info("Run %s created for thread %s", run.run_id, thread_id)
        return run

    def get(self, run_id: str) -> Run | None:
        """Return a run by id."""
        return self._runs.get(run_id)

    def submitted(self, request_id: str) -> Run | None:
        """Find a retained submission, including a completed one whose response was lost."""
        return next((run for run in self._runs.values() if request_id and run.request_id == request_id), None)

    def active(self) -> list[Run]:
        """Return the runs that are still executing."""
        return [run for run in self._runs.values() if run.state in (RunState.RUNNING, RunState.WAITING_APPROVAL)]


class ThreadStore:
    """Conversation threads persisted as JSON files in the data dir."""

    def __init__(self, root: Path | None = None) -> None:
        """Use `<data>/threads` unless another folder is given (tests)."""
        self.root = root or (data_dir() / "threads")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.error("Cannot create threads dir %s: %s", self.root, exc)
            raise

    def _path(self, thread_id: str) -> Path:
        """Return the file of a thread, refusing unsafe ids."""
        if not is_safe_id(thread_id):
            raise ValueError("invalid thread id")
        return self.root / f"{thread_id}.json"

    def load(self, thread_id: str) -> dict[str, Any]:
        """Return a thread document (empty skeleton when it does not exist)."""
        path = self._path(thread_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("id") != thread_id
                    or any(not isinstance(data.get(key), list) or any(not isinstance(row, dict) for row in data[key])
                           for key in ("messages", "transcript"))
                    or not isinstance(data.get("updated_at", ""), str)):
                raise ValueError("Invalid thread format")
            return data
        except FileNotFoundError:
            logger.debug("Starting thread %s", thread_id)
            return {"id": thread_id, "title": "", "project": "", "messages": [], "transcript": [], "updated_at": ""}
        except (OSError, ValueError) as exc:
            logger.error("Thread %s unreadable, preserving original: %s", thread_id, exc)
            raise

    def save(self, thread: dict[str, Any]) -> None:
        """Write a thread atomically (temp file + replace)."""
        thread["updated_at"] = utc_now().isoformat()
        if not thread.get("title"):
            first = next((t.get("text", "") for t in thread.get("transcript", []) if t.get("role") == "user"), "")
            thread["title"] = first[:THREAD_TITLE_CHARS] or "Nueva tarea"
        path = self._path(thread["id"])
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(thread, ensure_ascii=False, default=str), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            logger.error("Cannot save thread %s: %s", thread["id"], exc)
            raise

    def list(self) -> list[dict[str, Any]]:
        """Return thread headers (no messages), newest first."""
        headers: list[dict[str, Any]] = []
        for path in self.root.glob("*.json"):
            try:
                data = self.load(path.stem)
            except (OSError, ValueError) as exc:
                logger.warning("Skipping unreadable thread %s: %s", path.name, exc)
                continue
            transcript = data.get("transcript", [])
            last = transcript[-1] if transcript else {}
            headers.append({
                "id": data.get("id", path.stem),
                "title": data.get("title", ""),
                "project": data.get("project", ""),
                "model": data.get("model", ""),
                "updated_at": data.get("updated_at", ""),
                "preview": str(last.get("text", ""))[:120],
            })
        headers.sort(key=lambda item: item.get("updated_at") or datetime.min.isoformat(), reverse=True)
        return headers

    def delete(self, thread_id: str) -> bool:
        """Delete a thread file; False when it did not exist."""
        path = self._path(thread_id)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            logger.info("Thread %s was already deleted", thread_id)
            return False
        except OSError as exc:
            logger.error("Cannot delete thread %s: %s", thread_id, exc)
            raise
