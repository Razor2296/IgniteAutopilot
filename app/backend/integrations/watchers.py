"""Background watchers: Ignite API extractions (Neon), folders, machine health and MCP tool watches.

Each watcher turns what it sees into `ActivityRecord`s; the activity log stores,
remembers and emails them. Watcher state survives restarts in `watch_state.json`.
MCP tool watches come from the registry (`"watch": [{"tool", "interval_seconds", "title"}]`
on a server): the engine calls that read-only tool on its interval and reports any
non-empty result, so connectors add watchers without engine code.
"""

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil
import psycopg

from backend.core.activity import ActivityLog
from backend.core.i18n import tr
from backend.core.ignite_rows import normalize_rows
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.paths import data_dir
from backend.core.policy import needs_approval
from backend.core.schemas import ActivityRecord, RunNotification, RunState
from backend.core.settings import database_url, get_settings
from backend.integrations.notifier import (
    RECONCILIATION_MODULE,
    RECONCILIATION_TOOLS,
    extract_azure_mirror_status,
    extract_batch_id,
    extract_document_lines,
    extract_pending_steps,
    extract_reconciliation_review_notice,
    extract_reconciliation_summary,
    extract_report_paths,
)
from backend.tools.mcp_host import NO_OUTPUT, MCPHost, qualify
from backend.tools.memory import connect

logger = get_logger("watchers")

IGNITE_BATCH_LIMIT = module_value("watchers", "ignite_batch_limit")
"""Max new extractions processed per poll."""

IGNITE_FIELDS_MAX = module_value("watchers", "ignite_fields_max")
"""Max extracted fields listed in one Ignite API notification (across all rows)."""

IGNITE_VALUE_MAX_CHARS = module_value("watchers", "ignite_value_max_chars")
"""Longest field value shown in an Ignite API notification."""

FOLDER_SCAN_MAX_FILES = module_value("watchers", "folder_scan_max_files")
"""Safety cap on files scanned per folder per cycle."""

FOLDER_REPORT_MAX = module_value("watchers", "folder_report_max")
"""Max files listed in one folder-change notification."""

HEALTH_ALERT_COOLDOWN_SECONDS = module_value("watchers", "health_alert_cooldown_seconds")
"""Minimum time between two alerts of the same kind."""

IGNORED_SUFFIXES = tuple(module_value("watchers", "ignored_suffixes"))
"""In-progress download/temp files the folder watcher ignores."""

MCP_WATCH_MIN_INTERVAL_SECONDS = module_value("watchers", "mcp_watch_min_interval_seconds")
"""Floor for registry-declared MCP watch intervals (protects third-party APIs)."""

MCP_WATCH_DEFAULT_INTERVAL_SECONDS = module_value("watchers", "mcp_watch_default_interval_seconds")
"""Interval of an MCP watch that does not declare one."""

SCHEDULE_CHECK_SECONDS = module_value("watchers", "schedule_check_seconds")
"""How often a scheduled routine checks whether one of its times has come."""

SCHEDULE_STEP_ATTEMPTS = module_value("watchers", "schedule_step_attempts")
"""Tries per step of a scheduled routine (a cloud node waking up or a running flow pass get another chance)."""

SCHEDULE_RETRY_SECONDS = module_value("watchers", "schedule_retry_seconds")
"""Wait between two tries of a failed scheduled step."""


class WatchState:
    """Small JSON file with each watcher's cursor."""

    def __init__(self, path: Path | None = None) -> None:
        """Load the state file (empty when missing or unreadable)."""
        self.path = path or (data_dir() / "watch_state.json")
        self.data: dict[str, Any] = {}
        if self.path.is_file():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Watch state unreadable, starting fresh: %s", exc)

    def save(self) -> None:
        """Persist the state."""
        try:
            self.path.write_text(json.dumps(self.data, default=str), encoding="utf-8")
        except OSError as exc:
            logger.error("Cannot save watch state: %s", exc)


def extraction_lines(extracted_info: Any) -> list[str]:
    """`• field: value` lines of an Ignite extraction ({row_1: {...}}), with a header per row when there are several."""
    rows = normalize_rows(extracted_info)
    lines: list[str] = []
    shown = 0
    for number, fields in enumerate(rows, start=1):
        if shown >= IGNITE_FIELDS_MAX:
            break
        if len(rows) > 1:
            lines.append(tr("ignite_row", number=number))
        for key, value in fields.items():
            if shown >= IGNITE_FIELDS_MAX:
                break
            lines.append(f"  • {key}: {str(value)[:IGNITE_VALUE_MAX_CHARS]}")
            shown += 1
    return lines


def format_extraction(row: dict[str, Any]) -> ActivityRecord:
    """Turn one `ignite.extractions` row into a notification record."""
    lines = extraction_lines(row.get("extracted_info"))
    size_kb = (row.get("file_size_bytes") or 0) / 1024
    detail = tr(
        "ignite_detail", name=row.get("file_name") or tr("ignite_unnamed"), kind=row.get("file_type") or row.get("media_type"),
        size_kb=size_kb, template=row.get("template_used"), model=f"{row.get('llm_provider') or ''} {row.get('model_used') or ''}".strip(),
        seconds=float(row.get("duration_seconds") or 0), tokens=row.get("total_tokens") or 0,
    ) + (tr("ignite_fields") + "\n".join(lines) if lines else "")
    return ActivityRecord(
        kind="watcher", title=tr("ignite_title", name=row.get("file_name") or tr("ignite_a_file")), detail=detail,
        meta={"watcher": "ignite", "extraction_id": str(row.get("id")), "file_name": row.get("file_name")},
    )


class IgniteWatcher:
    """Polls `ignite.extractions` (read-only) and reports every new file."""

    def __init__(self, activity: ActivityLog, state: WatchState) -> None:
        """Bind the activity log and the shared state."""
        self.activity = activity
        self.state = state
        self.last_error = ""

    @staticmethod
    def _fetch_sync(url: str, since: str) -> list[dict[str, Any]]:
        """Query new extractions on a read-only connection."""
        sql = (
            "select id, created_at, media_type, template_used, file_name, file_type, file_size_bytes, "
            "llm_provider, model_used, duration_seconds, total_tokens, extracted_info "
            "from ignite.extractions where created_at > %s order by created_at asc limit %s"
        )
        with connect(url, read_only=True) as conn:
            cur = conn.execute(sql, (since, IGNITE_BATCH_LIMIT))
            names = [col.name for col in cur.description]
            return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]

    async def fetch_new(self, since: str) -> list[dict[str, Any]]:
        """Return extractions created after `since` (ISO time), oldest first."""
        url = database_url()
        if not url:
            raise RuntimeError("AUTOPILOT_DATABASE_URL not configured")
        try:
            return await asyncio.to_thread(self._fetch_sync, url, since)
        except psycopg.errors.UndefinedTable as exc:
            raise RuntimeError("ignite.extractions does not exist (enable RAG_PERSIST_ENABLED in Ignite API)") from exc
        except psycopg.Error as exc:
            raise RuntimeError(f"Neon query failed: {exc}") from exc

    async def poll_once(self) -> int:
        """Report new extractions once; returns how many were reported."""
        since = self.state.data.get("ignite_since") or datetime.now(timezone.utc).isoformat()
        self.state.data.setdefault("ignite_since", since)
        rows = await self.fetch_new(since)
        for row in rows:
            await self.activity.record(format_extraction(row))
            self.state.data["ignite_since"] = row["created_at"].isoformat()
        if rows:
            self.state.save()
            logger.info("Ignite watcher reported %d new file(s)", len(rows))
        return len(rows)


def snapshot_folder(folder: str) -> dict[str, float]:
    """Return {path: mtime} for the files directly and recursively under `folder`."""
    files: dict[str, float] = {}
    for root, _dirs, names in os.walk(folder):
        for name in names:
            if name.endswith(IGNORED_SUFFIXES) or name.startswith("~$"):
                continue
            path = os.path.join(root, name)
            try:
                files[path] = os.path.getmtime(path)
            except OSError as exc:
                logger.debug("Skipping %s during folder scan: %s", path, exc)
                continue
            if len(files) >= FOLDER_SCAN_MAX_FILES:
                logger.warning("Folder %s exceeds %d files; scan truncated", folder, FOLDER_SCAN_MAX_FILES)
                return files
    return files


def diff_snapshots(before: dict[str, float], after: dict[str, float]) -> tuple[list[str], list[str]]:
    """Return (new files, modified files) between two snapshots."""
    new = [path for path in after if path not in before]
    changed = [path for path, mtime in after.items() if path in before and mtime > before[path]]
    return sorted(new), sorted(changed)


class FolderWatcher:
    """Reports files that appear or change in the watched folders."""

    def __init__(self, activity: ActivityLog, folders: list[str]) -> None:
        """Bind the activity log; the first scan only builds the baseline."""
        self.activity = activity
        self.folders = [folder for folder in folders if os.path.isdir(folder)]
        self.snapshots: dict[str, dict[str, float]] = {}

    async def poll_once(self) -> int:
        """Scan every folder once; returns how many changes were reported."""
        reported = 0
        for folder in self.folders:
            after = await asyncio.to_thread(snapshot_folder, folder)
            before = self.snapshots.get(folder)
            self.snapshots[folder] = after
            if before is None:
                continue
            new, changed = diff_snapshots(before, after)
            if not (new or changed):
                continue
            listed = [f"  + {Path(p).name}" for p in new[:FOLDER_REPORT_MAX]] + [f"  ~ {Path(p).name}" for p in changed[:FOLDER_REPORT_MAX]]
            await self.activity.record(ActivityRecord(
                kind="watcher", title=tr("folder_title", new=len(new), changed=len(changed), folder=Path(folder).name),
                detail=tr("folder_detail", folder=folder) + "\n".join(listed),
                meta={"watcher": "folder", "folder": folder, "new": new[:FOLDER_REPORT_MAX], "changed": changed[:FOLDER_REPORT_MAX]},
            ))
            reported += len(new) + len(changed)
        return reported


def health_snapshot() -> dict[str, Any]:
    """Return CPU, RAM and per-disk usage."""
    disks = {}
    for part in psutil.disk_partitions(all=False):
        try:
            disks[part.mountpoint] = psutil.disk_usage(part.mountpoint).percent
        except OSError as exc:
            logger.debug("Disk %s not readable: %s", part.mountpoint, exc)
            continue
    return {"cpu": psutil.cpu_percent(interval=0.5), "memory": psutil.virtual_memory().percent, "disks": disks}


def health_text(snapshot: dict[str, Any]) -> str:
    """Readable health summary: 'CPU 20% · RAM 93% · Disco C:\\ 92%'."""
    parts = [f"CPU {snapshot.get('cpu', 0):.0f}%", f"RAM {snapshot.get('memory', 0):.0f}%"]
    parts += [tr("health_disk", mount=mount, percent=percent) for mount, percent in (snapshot.get("disks") or {}).items()]
    return " · ".join(parts)


class HealthWatcher:
    """Alerts when a disk or the RAM crosses its threshold (with cooldown)."""

    def __init__(self, activity: ActivityLog, state: WatchState) -> None:
        """Bind the activity log and the shared state (stores alert cooldowns)."""
        self.activity = activity
        self.state = state
        self.latest: dict[str, Any] = {}

    def _cooled_down(self, key: str) -> bool:
        """True when no alert of this kind was sent within the cooldown."""
        last = self.state.data.get("health_alerts", {}).get(key)
        return not last or (datetime.now(timezone.utc).timestamp() - float(last)) > HEALTH_ALERT_COOLDOWN_SECONDS

    async def poll_once(self) -> int:
        """Check thresholds once; returns how many alerts were raised."""
        settings = get_settings()
        self.latest = await asyncio.to_thread(health_snapshot)
        alerts: list[tuple[str, str]] = []
        for mount, percent in self.latest["disks"].items():
            if percent >= settings.disk_alert_percent:
                alerts.append((f"disk:{mount}", tr("alert_disk", mount=mount, percent=percent)))
        if self.latest["memory"] >= settings.memory_alert_percent:
            alerts.append(("memory", tr("alert_ram", percent=self.latest["memory"])))
        raised = 0
        for key, title in alerts:
            if not self._cooled_down(key):
                continue
            await self.activity.record(ActivityRecord(
                kind="watcher", title=title, detail=health_text(self.latest), meta={"watcher": "health", "key": key, **self.latest},
            ))
            self.state.data.setdefault("health_alerts", {})[key] = datetime.now(timezone.utc).timestamp()
            raised += 1
        if raised:
            self.state.save()
        return raised


class MCPToolWatch:
    """Calls one read-only MCP tool on an interval and reports its non-empty output."""

    def __init__(self, activity: ActivityLog, host: MCPHost, server: str, spec: dict[str, Any]) -> None:
        """Bind the host and the registry spec of this watch."""
        self.activity = activity
        self.host = host
        self.tool_name = qualify(server, str(spec.get("tool", "")))
        self.arguments = spec.get("arguments") or {}
        self.title = str(spec.get("title") or self.tool_name)
        self.description = str(spec.get("description") or "")
        self.interval = max(MCP_WATCH_MIN_INTERVAL_SECONDS, int(spec.get("interval_seconds") or MCP_WATCH_DEFAULT_INTERVAL_SECONDS))

    async def poll_once(self) -> int:
        """Run the tool once; record one activity when it returns text. Only tools that need no approval run unattended."""
        tool = self.host.tool(self.tool_name)
        if tool is None:
            raise RuntimeError(tr("watch_not_connected", tool=self.tool_name))
        if needs_approval(tool.risk, approve_for_me=False):
            raise RuntimeError(tr("watch_needs_approval", tool=self.tool_name, risk=tool.risk.value))
        text, is_error = await self.host.call(self.tool_name, self.arguments)
        if is_error:
            raise RuntimeError(text[:300])
        if not text.strip() or text == NO_OUTPUT:
            return 0
        await self.activity.record(ActivityRecord(
            kind="watcher", title=self.title, detail=text, meta={"watcher": "mcp", "tool": self.tool_name},
        ), email=self.tool_name not in RECONCILIATION_TOOLS)
        return 1


def mcp_watches(activity: ActivityLog, host: MCPHost | None) -> list[MCPToolWatch]:
    """Build the MCP tool watches declared in the registry of enabled servers (none when AUTOPILOT_MCP_WATCHES_ENABLED=false)."""
    if host is None or not get_settings().mcp_watches_enabled:
        return []
    watches = []
    for server, config in host.registry.get("servers", {}).items():
        if config.get("enabled", True) is False:
            continue
        for spec in config.get("watch") or []:
            if isinstance(spec, dict) and spec.get("tool"):
                watches.append(MCPToolWatch(activity, host, server, spec))
    return watches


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

    def __init__(self, activity: ActivityLog, host: MCPHost, state: WatchState, name: str, spec: dict[str, Any]) -> None:
        """Bind the host, the shared state and the registry spec (`at`: 'HH:MM' list or the name of a Settings list)."""
        self.activity = activity
        self.host = host
        self.state = state
        self.key = f"schedule:{name}"
        at = spec.get("at") or []
        self.times = parse_times(getattr(get_settings(), at, []) if isinstance(at, str) else at)
        self.steps = [str(step) for step in spec.get("steps") or []]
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
        batch_id = ""
        reconciliation_id = ""
        review_output = ""
        publication = ""
        failed_actions = 0
        for step in self.steps:
            publishing = step.endswith("__publish_reconciliation_mirrors")
            arguments: dict[str, Any] = {}
            if step.endswith(("__reconcile_flow", "__process_payment_inbox")):
                arguments["scheduled"] = True
            if batch_id and step.endswith("__reconcile_flow"):
                arguments["batch_id"] = batch_id
            elif publishing:
                if not reconciliation_id:
                    logger.info("Scheduled mirror skipped: no AUTOPILOT_RECONCILIATION_ID from earlier steps")
                    continue
                arguments["run_id"] = reconciliation_id
            output, succeeded = await self._run_step(step, arguments)
            if publishing:
                publication = extract_azure_mirror_status(output) if succeeded else "pending"
            elif succeeded and step in RECONCILIATION_TOOLS:
                reconciliation_id = ""
                publication = ""
                review_output = output if (extract_reconciliation_review_notice(output) or extract_pending_steps(output)
                                           or extract_azure_mirror_status(output) == "pending") else ""
            visible_lines = []
            for line in output.splitlines():
                if line.startswith("AUTOPILOT_BATCH_ID="):
                    try:
                        batch_id = str(uuid.UUID(line.partition("=")[2].strip()))
                    except ValueError:
                        logger.warning("Scheduled intake returned an invalid batch identifier")
                    continue
                if not publishing and step in RECONCILIATION_TOOLS and line.startswith("AUTOPILOT_RECONCILIATION_ID="):
                    try:
                        reconciliation_id = str(uuid.UUID(line.partition("=")[2].strip()))
                    except ValueError:
                        logger.warning("Scheduled reconciliation returned an invalid run identifier")
                    continue
                if not line.startswith("AUTOPILOT_"):
                    visible_lines.append(line)
            if "AUTOPILOT_AWAITING_APPROVAL=true" in output.splitlines():
                reconciliation_id = ""
            visible_output = "\n".join(visible_lines)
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
        if review_output:
            summary, metrics = extract_reconciliation_summary(review_output) or ("", {})
            files = extract_report_paths(review_output)
            notice = extract_reconciliation_review_notice(review_output)
            pending = extract_pending_steps(review_output)
            if publication == "confirmed":
                pending = [step for step in pending if step != "azure"]
            notification = RunNotification(
                state=RunState.DONE, module=RECONCILIATION_MODULE, task=self.title, answer=notice, summary=summary,
                metrics=metrics, review_notice=notice, azure_mirror=publication or extract_azure_mirror_status(review_output),
                pending_steps=pending,
                documents=extract_document_lines(review_output), batch_id=extract_batch_id(review_output, files),
                actions=len(outputs), failed_actions=failed_actions, files=files,
            )
        await self.activity.record(ActivityRecord(
            kind="run" if notification else "watcher", title=self.title, detail=detail, run_notification=notification,
            meta={"watcher": "schedule", "schedule": self.key, "slot": slot.isoformat()},
        ), email=RECONCILIATION_TOOLS.isdisjoint(self.steps))
        return 1


def scheduled_routines(activity: ActivityLog, host: MCPHost | None, state: WatchState) -> list[ScheduledRoutine]:
    """Build the registry's `schedules` (none when AUTOPILOT_MCP_WATCHES_ENABLED=false)."""
    if host is None or not get_settings().mcp_watches_enabled:
        return []
    return [ScheduledRoutine(activity, host, state, name, spec) for name, spec in (host.registry.get("schedules") or {}).items()
            if isinstance(spec, dict) and spec.get("steps")]


class WatcherManager:
    """Runs every watcher on its own interval until stopped."""

    def __init__(self, activity: ActivityLog, host: MCPHost | None = None) -> None:
        """Create the watchers enabled in settings plus the registry's MCP tool watches."""
        settings = get_settings()
        self.state = WatchState()
        self.ignite = IgniteWatcher(activity, self.state) if settings.ignite_watch_enabled else None
        self.folders = FolderWatcher(activity, settings.watch_folders)
        self.health = HealthWatcher(activity, self.state)
        self.mcp = mcp_watches(activity, host)
        self.schedules = scheduled_routines(activity, host, self.state)
        self.status: dict[str, dict[str, Any]] = {}
        self._tasks: list[asyncio.Task] = []

    async def _loop(self, name: str, watcher: Any, interval: int) -> None:
        """Poll one watcher forever, recording its status for the UI."""
        labels = {"title": watcher.title, "description": watcher.description} if isinstance(watcher, (MCPToolWatch, ScheduledRoutine)) else {}
        while True:
            try:
                count = await watcher.poll_once()
                self.status[name] = {"ok": True, "last_run": datetime.now(timezone.utc).isoformat(), "last_count": count, "error": "", **labels}
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a failing watcher logs and retries next cycle
                logger.warning("Watcher %s failed: %s", name, exc)
                self.status[name] = {"ok": False, "last_run": datetime.now(timezone.utc).isoformat(), "last_count": 0, "error": str(exc)[:300], **labels}
            await asyncio.sleep(interval)

    def start(self) -> None:
        """Launch the watcher tasks."""
        settings = get_settings()
        if self.ignite is not None:
            self._tasks.append(asyncio.create_task(self._loop("ignite", self.ignite, settings.ignite_watch_interval_seconds)))
        self._tasks.append(asyncio.create_task(self._loop("folders", self.folders, settings.watch_interval_seconds)))
        self._tasks.append(asyncio.create_task(self._loop("health", self.health, settings.watch_interval_seconds)))
        for watch in self.mcp:
            self._tasks.append(asyncio.create_task(self._loop(f"mcp:{watch.tool_name}", watch, watch.interval)))
        for routine in self.schedules:
            self._tasks.append(asyncio.create_task(self._loop(routine.key, routine, SCHEDULE_CHECK_SECONDS)))
        logger.info("Watchers started: %d task(s)", len(self._tasks))

    async def stop(self) -> None:
        """Cancel every watcher task."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("Watchers stopped")
