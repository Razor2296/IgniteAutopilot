"""Watcher alerts on demand: not emailed automatically, readable health text, activity report tools."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest

from backend.core.schemas import ActivityRecord
from backend.core.settings import get_settings
from backend.integrations.activity import ActivityLog
from backend.integrations.watchers import health_text
from mcp_servers.core import email_server

logger = logging.getLogger(__name__)


class SpyNotifier:
    """Notifier double that records what would be emailed."""

    def __init__(self) -> None:
        """Start empty."""
        self.sent: list[str] = []

    async def notify(self, record: ActivityRecord) -> bool:
        """Record the title instead of emailing."""
        self.sent.append(record.title)
        return True


def test_watchers_are_not_emailed_by_default():
    """Automatic alerts are on demand; tasks are still emailed."""
    settings = get_settings()
    assert settings.notify_watchers is False and settings.notify_activity is True


@pytest.mark.asyncio
async def test_activity_log_emails_runs_but_not_watchers(tmp_path):
    """A watcher alert is stored but not emailed; a finished task is emailed."""
    spy = SpyNotifier()
    log = ActivityLog(memory=None, notifier=spy, db_path=tmp_path / "activity.db")
    await log.record(ActivityRecord(kind="watcher", title="RAM al 93%", detail="CPU 20% · RAM 93%"))
    await log.record(ActivityRecord(kind="run", title="Completada: CV", detail="..."))
    await asyncio.sleep(0.05)
    assert spy.sent == ["Completada: CV"]
    assert [item["title"] for item in log.list()] == ["Completada: CV", "RAM al 93%"]


def test_health_text_is_readable():
    """The health alert reads like a sentence, not JSON."""
    assert health_text({"cpu": 20.4, "memory": 92.6, "disks": {"C:\\": 92.4}}) == "CPU 20% · RAM 93% · Disco C:\\ 92%"


@pytest.fixture
def activity_db(tmp_path, monkeypatch):
    """An activity log with a recent alert, a recent task and an old alert."""
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    log = ActivityLog(memory=None, notifier=None, db_path=tmp_path / "activity.db")
    now = datetime.now(timezone.utc)
    log._insert(ActivityRecord(kind="watcher", title="RAM al 93%", detail="CPU 20% · RAM 93%", at=now))
    log._insert(ActivityRecord(kind="run", title="Completada: CV", detail="ok", at=now))
    log._insert(ActivityRecord(kind="watcher", title="Disco C:\\ al 96%", detail="viejo", at=now - timedelta(days=3)))
    return tmp_path


def test_activity_report_filters_kind_and_window(activity_db):
    """Only alerts of the requested window and kind are listed."""
    text = email_server.activity_report(hours=24)
    assert "RAM al 93%" in text and "CV" not in text and "Disco" not in text
    assert "Completada: CV" in email_server.activity_report(hours=24, kinds="run")
    with pytest.raises(email_server.ToolError):
        email_server.activity_report(kinds="spam")


@pytest.mark.asyncio
async def test_send_activity_report_emails_the_user(activity_db, monkeypatch):
    """The on-demand report goes to the user's own address with an HTML body."""
    sent = {}

    async def fake_send(to, subject, plain, html_body=None):
        """Capture the email instead of sending it."""
        sent.update(to=to, subject=subject, plain=plain, html=html_body)
        return True

    monkeypatch.setattr(email_server.notifier, "send", fake_send)
    assert "1 records" in await email_server.send_activity_report(hours=24), "tool output is for the model: English"
    assert sent["to"] == email_server.notifier.recipient and "Avisos automáticos" in sent["subject"]
    assert "RAM al 93%" in sent["plain"] and "<li>" in sent["html"]
