"""Activity log: every run and watcher event is stored locally, remembered and emailed."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from engine.logging_setup import data_dir, get_logger
from engine.memory import MemoryStore
from engine.notifier import EmailNotifier
from engine.schemas import ActivityRecord
from engine.settings import get_settings

logger = get_logger("activity")

ACTIVITY_LIST_LIMIT = 200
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

    async def record(self, record: ActivityRecord, email: bool = True) -> int:
        """Store a record, then remember and email it in the background."""
        row_id = self._insert(record)
        logger.info("Activity #%d %s: %s", row_id, record.kind, record.title[:100])
        settings = get_settings()
        wants_email = email and (settings.notify_activity if record.kind == "run" else settings.notify_watchers)
        asyncio.create_task(self._fan_out(row_id, record, wants_email))
        return row_id

    async def _fan_out(self, row_id: int, record: ActivityRecord, wants_email: bool) -> None:
        """Remember the record in Neon and email it; failures only log."""
        if self.memory is not None and self.memory.enabled:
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
            {"id": r[0], "at": r[1], "kind": r[2], "title": r[3], "detail": r[4], "meta": json.loads(r[5] or "{}"), "emailed": bool(r[6])}
            for r in rows
        ]
