"""Activity log: every run and watcher event is stored locally, remembered and emailed."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from backend.core.i18n import current_language
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.paths import data_dir
from backend.core.schemas import ActivityRecord, RunNotification, RunState
from backend.core.settings import get_settings
from backend.integrations.notifier import RECONCILIATION_MODULE, EmailNotifier
from backend.tools.memory import MemoryStore

logger = get_logger("activity")

ACTIVITY_LIST_LIMIT = module_value("activity", "activity_list_limit")
"""Max records returned to the UI."""


class ActivityLog:
    """SQLite-backed log with fan-out to Neon memory and email."""

    def __init__(self, memory: MemoryStore | None, notifier: EmailNotifier | None, db_path: Path | None = None) -> None:
        """Open (or create) the local activity database."""
        self.memory = memory
        self.notifier = notifier
        self.db_path = db_path or (data_dir() / "activity.db")
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "create table if not exists activity (id integer primary key autoincrement, at text not null, "
                    "kind text not null, title text not null, detail text not null, meta text not null, emailed integer not null default 0)"
                )
        except sqlite3.Error as exc:
            logger.error("Activity DB init failed at %s: %s", self.db_path, exc)
            raise

    async def record_decision(self, tool: str, event: dict) -> None:
        """Notify only for a saved proposal, review request or explicit owner decision."""
        pending = event["state"] == "pending"
        review = event["review"]
        if pending:
            if tool not in ("documents__reconcile_payments", "documents__reconcile_flow", "documents__reconcile_pending",
                            "documents__payment_flow_pass"):
                return
        elif event.get("operational"):
            if tool != "documents__decide_reconciliation":
                return
        elif tool != ("documents__record_reconciliation_review" if review else "documents__approve_reconciliation_test"):
            return
        report = event.get("report")
        notice = RunNotification(
            state=RunState.WAITING_APPROVAL if pending else RunState.DONE, module=RECONCILIATION_MODULE,
            decision_status=event["state"], language=current_language(), advisory=review,
            answer="", actions=0, failed_actions=0, documents=event["invoices"],
            operational=event.get("operational", False), items=event.get("items", []),
            azure_mirror="" if event.get("mirrored") is None else ("confirmed" if event["mirrored"] else "pending"),
            files=[report] if report and not review and event["state"] == "approved" else [],
        )
        await self.record(ActivityRecord(kind="run", title=f"{tool} · {notice.decision_status}",
                                         run_notification=notice), remember=False)

    def _insert(self, record: ActivityRecord) -> int:
        """Persist a record and return its id."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cur = conn.execute(
                    "insert into activity (at, kind, title, detail, meta) values (?, ?, ?, ?, ?)",
                    (record.at.isoformat(), record.kind, record.title, record.detail, json.dumps(record.meta, default=str)),
                )
                return int(cur.lastrowid)
        except sqlite3.Error as exc:
            logger.error("Activity insert failed: %s", exc)
            raise

    def _mark_emailed(self, row_id: int) -> None:
        """Flag a record as delivered by email."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("update activity set emailed = 1 where id = ?", (row_id,))
        except sqlite3.Error as exc:
            logger.warning("Cannot mark activity %d as emailed: %s", row_id, exc)

    async def record(self, record: ActivityRecord, email: bool = True, remember: bool = True) -> int:
        """Store a record, then remember and email it in the background.

        Runs follow `notify_activity`, watcher events `notify_watchers`; for actions the caller
        decides (`email`) from `notify_actions`. Actions are not embedded in Neon one by one:
        the run summary that lists them is.
        """
        row_id = self._insert(record)
        logger.info("Activity #%d %s: %s", row_id, record.kind, record.title[:100])
        settings = get_settings()
        if record.kind == "run":
            wanted = settings.notify_activity
        elif record.kind == "action":
            wanted = True
        else:
            wanted = settings.notify_watchers
        asyncio.create_task(self._fan_out(row_id, record, email and wanted, remember))
        return row_id

    async def _fan_out(self, row_id: int, record: ActivityRecord, wants_email: bool, remember: bool = True) -> None:
        """Remember the record in Neon and email it; failures only log."""
        if remember and self.memory is not None and self.memory.enabled:
            try:
                await self.memory.remember("activity", f"{record.title}\n{record.detail}", title=record.title, source=record.kind, meta=record.meta)
            except (RuntimeError, ValueError) as exc:
                logger.warning("Activity #%d not remembered: %s", row_id, exc)
        if wants_email and self.notifier is not None and await self.notifier.notify(record):
            self._mark_emailed(row_id)

    def list(self, limit: int = ACTIVITY_LIST_LIMIT) -> list[dict[str, Any]]:
        """Return the newest records for the UI."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                rows = conn.execute(
                    "select id, at, kind, title, detail, meta, emailed from activity order by id desc limit ?", (limit,)
                ).fetchall()
        except sqlite3.Error as exc:
            logger.error("Activity list failed: %s", exc)
            return []
        return [
            {"id": r[0], "at": r[1], "kind": r[2], "title": r[3], "detail": r[4], "meta": _parse_meta(r[0], r[5]), "emailed": bool(r[6])}
            for r in rows
        ]


def _parse_meta(row_id: int, raw: str | None) -> dict[str, Any]:
    """Decode a stored `meta` JSON column ({} when empty or corrupt)."""
    try:
        value = json.loads(raw or "{}")
    except ValueError as exc:
        logger.warning("Activity #%s has unreadable meta: %s", row_id, exc)
        return {}
    return value if isinstance(value, dict) else {}
