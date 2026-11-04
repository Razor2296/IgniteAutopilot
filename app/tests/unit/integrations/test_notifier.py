"""Email notifier: activity rendering and HTML escaping."""

import logging
from datetime import datetime, timezone

from backend.core.schemas import ActivityRecord
from backend.integrations.notifier import render_activity

logger = logging.getLogger(__name__)


def test_render_activity_escapes_html():
    """Notification HTML escapes model/tool text."""
    record = ActivityRecord(kind="run", title="<script>x</script>", detail="a & b", at=datetime(2026, 11, 1, tzinfo=timezone.utc))
    subject, plain, html_body = render_activity(record)
    assert subject.startswith("[Ignite Autopilot]")
    assert "<script>" not in html_body and "&lt;script&gt;" in html_body
    assert "a & b" in plain
