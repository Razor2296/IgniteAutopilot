"""Schedule registered MCP steps and record each completed pass."""

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.policy import needs_approval
from backend.core.schemas import ActivityRecord
from backend.core.settings import get_settings
from backend.integrations.activity import ActivityLog
from backend.processes import registry
from backend.tools.mcp_host import NO_OUTPUT, MCPHost, timeout_prefix

if TYPE_CHECKING:
    from backend.integrations.watchers import WatchState

logger = get_logger("scheduler")

SCHEDULE_CHECK_SECONDS = module_value("watchers", "schedule_check_seconds")
"""How often a scheduled routine checks whether one of its times has come."""

SCHEDULE_STEP_ATTEMPTS = module_value("watchers", "schedule_step_attempts")
"""Tries per step of a scheduled routine (a cloud node waking up or a running flow pass get another chance)."""

SCHEDULE_RETRY_SECONDS = module_value("watchers", "schedule_retry_seconds")
"""Wait between two tries of a failed scheduled step."""


def parse_times(values: list[str]) -> list[tuple[int, int]]:
    """Valid 'HH:MM' local times as sorted (hour, minute) pairs; invalid entries are logged and skipped."""
    times = set()
    for value in values:
        try:
            hour, minute = (int(part) for part in str(value).strip().split(":"))
        except ValueError:
            logger.warning("Ignoring scheduled time %r (expected HH:MM)", value)
            continue
        if 0 <= hour < 24 and 0 <= minute < 60:
            times.add((hour, minute))
        else:
            logger.warning("Ignoring scheduled time %r (out of range)", value)
    return sorted(times)


def latest_slot(times: list[tuple[int, int]], now: datetime) -> datetime | None:
    """The most recent scheduled time at or before `now` (today or yesterday), local time."""
    candidates = [
        (now - timedelta(days=back)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        for back in (0, 1) for hour, minute in times
    ]
    past = [slot for slot in candidates if slot <= now]
    return max(past) if past else None


class ScheduledRoutine:
    """Runs a registry schedule — MCP tool steps in order — at fixed local times; a time missed while the PC was off
    runs once at the next start (`catch_up`). Only steps that need no approval run unattended."""

    def __init__(self, activity: ActivityLog, host: MCPHost, state: "WatchState", name: str, spec: dict[str, Any]) -> None:
        """Bind the host, the shared state and the registry spec (`at`: 'HH:MM' list or the name of a Settings list)."""
        self.activity = activity
        self.host = host
        self.state = state
        self.key = f"schedule:{name}"
        at = spec.get("at") or []
        self.times = parse_times(registry.schedule_times(at) if isinstance(at, str) else at)
        self.steps = [str(step) for step in spec.get("steps") or []]
        self.no_retry_on_timeout = set(spec.get("no_retry_on_timeout") or [])
        self.catch_up = bool(spec.get("catch_up", True))
        self.title = str(spec.get("title") or name)
        self.description = str(spec.get("description") or "")

    def due_slot(self, now: datetime) -> datetime | None:
        """The slot to run now, or None; a slot older than one check is skipped unless `catch_up`."""
        slot = latest_slot(self.times, now)
        if slot is None:
            return None
        last = self.state.data.get(self.key)
        if last and datetime.fromisoformat(last) >= slot:
            return None
        if not self.catch_up and (now - slot).total_seconds() > 2 * SCHEDULE_CHECK_SECONDS:
            self.state.data[self.key] = now.isoformat()
            self.state.save()
            return None
        return slot

    async def _run_step(self, step: str, arguments: dict[str, Any] | None = None) -> tuple[str, bool]:
        """Run one step with retries and report whether dependent steps may continue."""
        detail = ""
        for attempt in range(1, SCHEDULE_STEP_ATTEMPTS + 1):
            tool = self.host.tool(step)
            if tool is None:
                detail = tr("watch_not_connected", tool=step)
            elif needs_approval(tool.risk, approve_for_me=False):
                return tr("watch_needs_approval", tool=step, risk=tool.risk.value), False
            else:
                text, is_error = await self.host.call(step, arguments or {})
                if not is_error:
                    return (text if text.strip() and text != NO_OUTPUT else ""), True
                detail = text[:300]
                if step in self.no_retry_on_timeout and text.startswith(timeout_prefix(step)):
                    logger.warning("Scheduled step %s exceeded its deadline, skipping replay for this slot", step)
                    break
            logger.warning("Scheduled step %s failed (try %d/%d): %s", step, attempt, SCHEDULE_STEP_ATTEMPTS, detail)
            if attempt < SCHEDULE_STEP_ATTEMPTS:
                await asyncio.sleep(SCHEDULE_RETRY_SECONDS)
        return f"✖ {step}: {detail}", False

    async def poll_once(self) -> int:
        """Run every step when a scheduled time has come; record one activity with their outputs."""
        now = datetime.now()
        slot = self.due_slot(now)
        if slot is None:
            return 0
        logger.info("Scheduled routine %s runs for %s", self.key, f"{slot:%Y-%m-%d %H:%M}")
        outputs = []
        passes = registry.scheduled_passes(self.steps)
        failed_actions = 0
        for step in self.steps:
            process = passes.get(step)
            arguments = process.arguments(step) if process else {}
            if arguments is None:
                continue
            output, succeeded = await self._run_step(step, arguments)
            if process:
                process.observe(step, output, succeeded)
            visible_output = registry.visible_output(output)
            if visible_output:
                outputs.append(visible_output)
            if not succeeded:
                failed_actions += 1
                logger.error("Scheduled routine %s stopped after required step %s failed", self.key, step)
                break
        self.state.data[self.key] = datetime.now().isoformat()
        self.state.save()
        detail = "\n\n".join(text for text in outputs if text) or tr("schedule_nothing_new")
        notification = None
        for process in dict.fromkeys(passes.values()):
            notice = process.notification(self.title, len(outputs), failed_actions)
            if notice:
                notification = notice
        await self.activity.record(ActivityRecord(
            kind="run" if notification else "watcher", title=self.title, detail=detail, run_notification=notification,
            meta={"watcher": "schedule", "schedule": self.key, "slot": slot.isoformat()},
        ), email=not any(registry.suppress_summary(step) for step in self.steps))
        return 1


def scheduled_routines(activity: ActivityLog, host: MCPHost | None, state: "WatchState") -> list[ScheduledRoutine]:
    """Build the registry's `schedules` (none when AUTOPILOT_MCP_WATCHES_ENABLED=false)."""
    if host is None or not get_settings().mcp_watches_enabled:
        return []
    return [ScheduledRoutine(activity, host, state, name, spec) for name, spec in (host.registry.get("schedules") or {}).items()
            if isinstance(spec, dict) and spec.get("steps")]
