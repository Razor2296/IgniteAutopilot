"""Activity log: every run and watcher event is stored locally, remembered and emailed."""

import asyncio
import hashlib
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


DELIVERY_POLL_SECONDS = module_value("activity", "delivery_poll_seconds")
"""Pause between checks for delayed decision emails."""

DELIVERY_LEASE_SECONDS = module_value("activity", "delivery_lease_seconds")
"""Recovery window for a sender interrupted during SMTP delivery."""

DELIVERY_MAX_ATTEMPTS = module_value("activity", "delivery_max_attempts")
"""Bound repeated SMTP attempts for a single decision."""


class ActivityLog:
    """SQLite-backed log with fan-out to Neon memory and email."""

    def __init__(self, memory: MemoryStore | None, notifier: EmailNotifier | None, db_path: Path | None = None) -> None:
        """Open (or create) the local activity database."""
        self.delivery_ready = asyncio.Event()
        self.memory = memory
        self.notifier = notifier
        self.db_path = db_path or (data_dir() / "activity.db")
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "create table if not exists activity (id integer primary key autoincrement, at text not null, "
                    "kind text not null, title text not null, detail text not null, meta text not null, emailed integer not null default 0)"
                )
                conn.execute(
                    """create table if not exists decision_mail (
                        activity_id integer primary key, process text not null, recipient text not null,
                        state text not null, payload text, attempts integer not null default 0,
                        due integer not null default 0, unique(process, recipient, state))"""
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
                            "documents__payment_flow_pass", "documents__process_payment_inbox"):
                return
        elif event.get("operational"):
            if tool != "documents__decide_reconciliation":
                return
        elif tool != ("documents__record_reconciliation_review" if review else "documents__approve_reconciliation_test"):
            return
        report = event.get("report")
        notice = RunNotification(
            state=RunState.WAITING_APPROVAL if pending or event["state"] == "confirming" else RunState.DONE,
            module=RECONCILIATION_MODULE,
            batch_id=event.get("batch_id") or "", report_sha256=event.get("report_sha256", ""),
            process_hash=event.get("process_hash", ""), process_start=event.get("started_at"),
            decision_status=event["state"], language=current_language(), advisory=review,
            answer="", actions=0, failed_actions=0, documents=event["invoices"],
            operational=event.get("operational", False), items=event.get("items", []),
            azure_mirror="" if event.get("mirrored") is None else ("confirmed" if event["mirrored"] else "pending"),
            files=[report] if report and not review and event["state"] == "approved" else [],
        )
        await self.record(ActivityRecord(kind="run", title=f"{tool} · {notice.decision_status}",
                                         meta={"process_hash": notice.process_hash, "batch_id": notice.batch_id,
                                               "run_id": event.get("run_id", ""), "case_id": event.get("case_id", "")},
                                         run_notification=notice), remember=False)

    def _recipient_key(self) -> str:
        """Bind retries to the original mailbox without storing its address."""
        address = self.notifier.recipient if self.notifier else ""
        return hashlib.sha256(address.strip().encode()).hexdigest() if address else ""

    def _insert(self, record: ActivityRecord, queue: bool = False) -> int:
        """Persist a record and return its id."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cur = conn.execute(
                    "insert into activity (at, kind, title, detail, meta) values (?, ?, ?, ?, ?)",
                    (record.at.isoformat(), record.kind, record.title, record.detail, json.dumps(record.meta, default=str)),
                )
                row_id = int(cur.lastrowid)
                notice = record.run_notification
                if notice and notice.decision_status and notice.process_hash:
                    process = json.dumps([record.meta.get("run_id") or notice.process_hash,
                                          notice.advisory, record.meta.get("case_id")])
                    if notice.decision_status != "pending":
                        conn.execute("update decision_mail set payload=null where process=? and "
                                     "(state='pending' or (state='confirming' and ? <> 'confirming'))",
                                     (process, notice.decision_status))
                    if queue:
                        conn.execute(
                            """insert into decision_mail(activity_id, process, recipient, state, payload)
                               select ?, ?, ?, ?, ? where not exists (
                                   select 1 from decision_mail where process=? and
                                   (state in ('approved','rejected') or (state='confirming' and ?='pending')))
                               on conflict(process, recipient, state) do nothing""",
                            (row_id, process, self._recipient_key(), notice.decision_status,
                             notice.model_dump_json(), process, notice.decision_status),
                        )
                return row_id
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
        settings = get_settings()
        if record.kind == "run":
            wanted = settings.notify_activity
        elif record.kind == "action":
            wanted = True
        else:
            wanted = settings.notify_watchers
        notice = record.run_notification
        queue = bool(email and wanted and notice and notice.decision_status and notice.process_hash and self._recipient_key())
        row_id = self._insert(record, queue)
        logger.info("Activity #%d %s: %s", row_id, record.kind, record.title[:100])
        if queue:
            self.delivery_ready.set()
        else:
            asyncio.create_task(self._fan_out(row_id, record, email and wanted, remember))
        return row_id

    def _claim_delivery(self) -> tuple | None:
        """Claim one due notice across workers and recover expired claims after restart.

        Raises:
            sqlite3.Error: The delivery could not be claimed.
        """
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("begin immediate")
            row = conn.execute(
                """select activity_id, payload, attempts, at, title from decision_mail join activity on id=activity_id
                   where payload is not null and due <= unixepoch() and recipient=? and attempts < ?
                   order by activity_id limit 1""", (self._recipient_key(), DELIVERY_MAX_ATTEMPTS),
            ).fetchone()
            if row:
                conn.execute("update decision_mail set due=unixepoch()+?, attempts=attempts+1 where activity_id=?",
                             (DELIVERY_LEASE_SECONDS, row[0]))
            return row

    async def deliver_next(self) -> bool:
        """Deliver a saved transition without replaying the business action.

        Raises:
            sqlite3.Error: The queue could not be read or updated.
        """
        if not self.notifier or not get_settings().notify_activity:
            return False
        row = self._claim_delivery()
        if not row:
            return False
        row_id, payload, attempts, at, title = row
        sent = False
        try:
            notice = RunNotification.model_validate_json(payload)
            record = ActivityRecord(kind="run", title=title, at=at, run_notification=notice)
            sent = await self.notifier.notify(record)
        except Exception as exc:
            logger.warning("Decision delivery #%d failed (%s)", row_id, type(exc).__name__)
        with sqlite3.connect(self.db_path) as conn:
            if sent:
                conn.execute("update activity set emailed=1 where id=?", (row_id,))
                conn.execute("update decision_mail set payload=null where activity_id=?", (row_id,))
            else:
                conn.execute("update decision_mail set due=unixepoch()+? where activity_id=? and attempts=?",
                             (DELIVERY_POLL_SECONDS * 2**attempts, row_id, attempts + 1))
                if attempts + 1 >= DELIVERY_MAX_ATTEMPTS:
                    logger.error("Decision delivery #%d exhausted its retry budget", row_id)
        return True

    async def deliver_decisions(self) -> None:
        """Drain persisted mail on startup, new activity and retry deadlines."""
        while True:
            self.delivery_ready.clear()
            try:
                if await self.deliver_next():
                    continue
            except sqlite3.Error as exc:
                logger.warning("Decision queue unavailable (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.delivery_ready.wait(), DELIVERY_POLL_SECONDS)
            except TimeoutError:
                logger.debug("Checking for delayed decision mail")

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
