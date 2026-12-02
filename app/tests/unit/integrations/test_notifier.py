"""Email notifier: activity rendering and HTML escaping."""

import logging
from datetime import datetime, timezone

import pytest

from backend.core.schemas import ActivityRecord, RunNotification, RunState
from backend.integrations.notifier import render_activity
from dbt_objects.scripts import notify_duplicate_audit

logger = logging.getLogger(__name__)


def test_render_activity_escapes_html():
    """Notification HTML escapes model/tool text."""
    record = ActivityRecord(kind="run", title="<script>x</script>", detail="a & b", at=datetime(2026, 11, 1, tzinfo=timezone.utc))
    subject, plain, html_body = render_activity(record)
    assert subject.startswith("[Ignite Autopilot]")
    assert "<script>" not in html_body and "&lt;script&gt;" in html_body
    assert "a & b" in plain


def test_render_run_leads_with_result_and_keeps_the_answer_readable():
    """Task email uses a short request, escapes rich text and preserves the full answer."""
    record = ActivityRecord(
        kind="run", title="Unfiltered title", detail="documents__reconcile_payments C:\\private",
        run_notification=RunNotification(
            state=RunState.DONE, task="Conciliar el lote 08EEDF6A",
            answer="**Para revisar**\n\n- Factura 04: diferencia de S/ 25.\n- <script> & `informe.xlsx`\n\n" + "a" * 1600 + "\nÚltimo detalle",
            actions=2, failed_actions=1,
        ),
    )
    subject, plain, html_body = render_activity(record)
    assert subject == "[Ignite Autopilot] Tarea finalizada · Conciliar el lote 08EEDF6A"
    assert html_body.index("Resultado") < html_body.index("Solicitud")
    assert "<strong>Para revisar</strong>" in html_body and "<li>Factura 04" in html_body
    assert "&lt;script&gt; &amp; <code>informe.xlsx</code>" in html_body
    assert "Último detalle" in plain and "**" not in plain
    assert "Acciones fallidas o denegadas: 1" in plain
    assert "C:\\private" not in plain and "documents__" not in html_body


@pytest.mark.asyncio
@pytest.mark.parametrize("result, subject", [
    ('{"results":[{"status":"fail","unique_id":"test.duplicate_invoice","failures":2}]}', "dbt detectó duplicados"),
    ('{"results":[{"status":"error","unique_id":"test.duplicate_invoice","failures":null}]}', "Falló la auditoría de duplicados de dbt"),
])
async def test_dbt_email_distinguishes_duplicates_from_audit_errors(tmp_path, monkeypatch, result, subject):
    """The dbt job reports actual failures distinctly from a check that could not run."""
    artifact = tmp_path / "run_results.json"
    artifact.write_text(result, encoding="utf-8")
    sent = []

    class FakeNotifier:
        """Capture email without contacting SMTP."""

        recipient = "owner@example.test"

        async def send(self, recipient, title, plain):
            """Store the generated message."""
            sent.append((recipient, title, plain))
            return True

    monkeypatch.setattr(notify_duplicate_audit, "EmailNotifier", FakeNotifier)
    assert await notify_duplicate_audit.notify("erp", artifact)
    assert len(sent) == 1 and subject in sent[0][1]
    assert ("test.duplicate_invoice: 2" in sent[0][2]) == ('"fail"' in result)
