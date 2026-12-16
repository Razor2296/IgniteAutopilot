"""Email notifier: activity rendering, HTML escaping and report attachments."""

import logging
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser

import pytest

from backend.core.schemas import ActivityRecord, RunNotification, RunState
from backend.integrations.notifier import (
    DEFAULT_EMAIL_MODULE,
    RECONCILIATION_MODULE,
    EmailNotifier,
    extract_batch_id,
    extract_document_lines,
    extract_pending_steps,
    extract_reconciliation_summary,
    extract_report_paths,
    parse_document_card,
    process_datetime_label,
    render_activity,
    resolve_email_module,
)
from dbt_objects.scripts import notify_duplicate_audit

logger = logging.getLogger(__name__)


def test_owner_email_keeps_missing_data_separate_from_payments():
    """Three unpaid invoices, one payment and two warnings must never become three payments."""
    items = [{"outcome": "pending", "invoice_number": number, "currency": "PEN", "invoice_total": amount}
             for number, amount in (("F001-000777", 1250.40), ("F001-000045", 354), ("F001-000052", 236))]
    items.extend([{"outcome": "unidentified", "currency": "PEN", "payment_reference": "PERE26MS0420519", "payment_amount": 11.16},
                  {"outcome": "unusable", "reason": "dbt source"}, {"outcome": "unusable", "reason": "internal path"}])
    notice = RunNotification(module=RECONCILIATION_MODULE, decision_status="pending", operational=True, language="es",
                             state=RunState.WAITING_APPROVAL, items=items, answer="", actions=2, failed_actions=1)
    record = ActivityRecord(kind="run", title="Task", run_notification=notice)
    subject, plain, body, files = render_activity(record)
    assert "Pendiente de aprobación" in subject and not files
    for rendered in (plain, body):
        assert "Facturas sin pago asociado · 3 · 1,840.40 PEN" in rendered
        assert "Pagos sin identificar · 1 · 11.16 PEN" in rendered
        assert "Registros con datos incompletos · 2" in rendered
        assert "dbt source" not in rendered and "internal path" not in rendered
        assert "seguirán pendientes de pago" in rendered
    notice.decision_status = "approved"
    notice.state = RunState.DONE
    notice.azure_mirror = "pending"
    subject, plain, body, _ = render_activity(record)
    assert "Aprobada" in subject and "parcial" not in subject.lower()
    assert "No necesitas volver a aprobar" in body


@pytest.mark.parametrize("language, warning", [("en", "Needs attention"), ("es", "Requiere atención")])
def test_decision_highlights_incomplete_invoice(language, warning):
    """Approval cannot hide an unreadable invoice or count its amount as reconciled."""
    notice = RunNotification(module=RECONCILIATION_MODULE, decision_status="approved", language=language,
                             state=RunState.DONE, answer="", actions=0, failed_actions=0,
                             items=[{"outcome": "matched", "invoice_number": "F-1", "invoice_total": 23, "currency": "USD"},
                                    {"outcome": "unusable", "invoice_number": "<F-2>", "invoice_total": 99, "reason": "private"}])
    subject, plain, body, _ = render_activity(ActivityRecord(kind="run", title="Task", run_notification=notice))
    assert warning in subject and "<F-2>" in plain
    assert body.index("&lt;F-2&gt;") < body.index("23.00 USD")
    assert "private" not in body + plain and "99.00" not in body + plain


def test_render_activity_escapes_html():
    """Notification HTML escapes model/tool text."""
    record = ActivityRecord(kind="run", title="<script>x</script>", detail="a & b", at=datetime(2026, 11, 1, tzinfo=timezone.utc))
    subject, plain, html_body, files = render_activity(record)
    assert subject.startswith("[Ignite Autopilot]")
    assert "<script>" not in html_body and "&lt;script&gt;" in html_body
    assert "a & b" in plain and files == []


def test_general_run_email_uses_request_summary_not_reconciler():
    """A non-reconciliation run uses the general template and request-based summary."""
    record = ActivityRecord(
        kind="run", title="Unfiltered title", detail="workspace__list_dir C:\\private",
        at=datetime(2026, 12, 2, 15, 57, tzinfo=timezone.utc),
        run_notification=RunNotification(
            state=RunState.DONE, module=DEFAULT_EMAIL_MODULE, language="es",
            task="Revisa la carpeta del proyecto",
            request="Revisa la carpeta del proyecto y resume los cambios",
            answer="**Listo**\n\n- Se listaron 3 archivos.\n- <script> & `nota.txt`\n\n" + "a" * 200,
            actions=2, failed_actions=1,
        ),
    )
    subject, plain, html_body, files = render_activity(record)
    assert subject.startswith("[Ignite Autopilot] Tarea de Autopilot")
    assert "Tarea de Autopilot" in html_body and "Tarea finalizada con errores" in html_body
    assert "Con errores" in html_body and "Autopilot completó tu solicitud" not in html_body
    assert "Conciliador de Pagos" not in subject and "Conciliador de Pagos" not in html_body
    assert "Solicitud de Autopilot: Revisa la carpeta del proyecto y resume los cambios" in html_body
    assert "Resultado" in html_body and "Se listaron 3 archivos" in html_body
    assert "Descargar informe Excel" not in html_body and "Detalle de movimientos" not in html_body
    assert html_body.index("Resultado") < html_body.rindex("Solicitud")
    assert "C:\\private" not in plain and "documents__" not in html_body
    assert files == []


def test_report_language_is_used_for_general_email_with_english_profile(monkeypatch):
    """A Spanish general run keeps Spanish labels even if the profile prefers English."""
    monkeypatch.setenv("AUTOPILOT_LANGUAGE", "en")
    record = ActivityRecord(
        kind="run", title="Task", at=datetime(2026, 12, 2, 15, 57, tzinfo=timezone.utc),
        run_notification=RunNotification(
            state=RunState.DONE, module=DEFAULT_EMAIL_MODULE, language="es",
            request="Revisa la carpeta adjunta.", answer="• Carpeta revisada.",
            actions=1, failed_actions=0,
        ),
    )
    subject, plain, body, _files = render_activity(record)
    assert "Tarea de Autopilot" in subject
    assert "Conciliador de Pagos" not in subject
    assert "Tarea finalizada" in body and "Solicitud" in plain and "Revisa la carpeta adjunta." in body


def test_resolve_email_module_selects_general_or_reconciliation():
    """Explicit module wins; recon payload heuristics apply when module is empty."""
    general = RunNotification(state=RunState.DONE, module=DEFAULT_EMAIL_MODULE, answer="ok", actions=1, failed_actions=0)
    recon = RunNotification(
        state=RunState.DONE, module=RECONCILIATION_MODULE, answer="ok", actions=1, failed_actions=0,
        metrics={"matched": 1, "review": 0, "pending": 0, "unidentified": 0, "bank": 0},
    )
    inferred = RunNotification(
        state=RunState.DONE, answer="ok", actions=1, failed_actions=0, batch_id="E2E-1",
    )
    assert resolve_email_module(general) == DEFAULT_EMAIL_MODULE
    assert resolve_email_module(recon) == RECONCILIATION_MODULE
    assert resolve_email_module(inferred) == RECONCILIATION_MODULE


def test_extract_report_paths_from_reconcile_summary():
    """Spanish and English report lines yield the Excel path once."""
    text = (
        "Conciliación: 2 conciliadas, 1 para revisar, 2 facturas pendientes de pago, 1 pagos sin identificar, 0 gastos bancarios.\n"
        r"Reporte: C:\Users\julcu\OneDrive\Ignite API\Autopilot\release\E2E-15-7B5D2C91\Conciliacion_E2E_7B5D2C91.xlsx"
        "\nReport: C:\\dup\\Conciliacion_E2E_7B5D2C91.xlsx"
    )
    assert extract_report_paths(text) == [
        r"C:\Users\julcu\OneDrive\Ignite API\Autopilot\release\E2E-15-7B5D2C91\Conciliacion_E2E_7B5D2C91.xlsx",
        r"C:\dup\Conciliacion_E2E_7B5D2C91.xlsx",
    ]


def test_extract_reconciliation_summary_from_main_output_line():
    """The opening reconcile line becomes the email summary and metric counts."""
    spanish = (
        "Conciliación: 2 conciliadas, 1 para revisar, 2 facturas pendientes de pago, "
        "1 pagos sin identificar, 0 gastos bancarios.\nReporte: C:\\x.xlsx"
    )
    english = (
        "Reconciliation: 3 matched, 0 to review, 1 invoices pending payment, "
        "1 unidentified payments, 2 bank charges."
    )
    assert extract_reconciliation_summary(spanish) == (
        "Conciliación: 2 conciliadas, 1 para revisar, 2 facturas pendientes de pago, "
        "1 pagos sin identificar, 0 gastos bancarios",
        {"matched": 2, "review": 1, "pending": 2, "unidentified": 1, "bank": 0},
    )
    assert extract_reconciliation_summary(english)[1] == {
        "matched": 3, "review": 0, "pending": 1, "unidentified": 1, "bank": 2,
    }


def test_extract_document_lines_marks_each_processed_item():
    """Every marked document line from the tool output is kept for the email result."""
    text = (
        "Conciliación: 2 conciliadas, 1 para revisar, 2 facturas pendientes de pago, "
        "1 pagos sin identificar, 0 gastos bancarios.\n"
        "Reporte: C:\\x.xlsx\n"
        "✔ E2E-01 (1,917.50) ↔ pago 1,917.50 del 30/11/2026 [alta, 100 pts: monto]\n"
        "✔ E2E-03 (4,248.00) ↔ pago 4,248.00 del 30/11/2026 [alta, 100 pts: monto]\n"
        "🔎 Revisar: E2E-04 (5,752.50) ↔ pago 5,721.50 del 30/11/2026 [50 pts: monto]\n"
        "⏳ Pendiente: E2E-02 · Proveedor · 2,926.40 PEN\n"
        "⏳ Pendiente: E2E-05 · Proveedor · 7,434.00 PEN\n"
        "❓ Sin identificar: 8,654.90 del 30/11/2026 · TRANSF-99 · COMPROBANTE-99.txt\n"
    )
    lines = extract_document_lines(text)
    assert len(lines) == 6
    assert lines[0].startswith("✔ E2E-01")
    assert lines[-1].startswith("❓ Sin identificar")


def test_extract_batch_id_from_report_and_documents():
    """The lote comes from the Excel name first, then from document identifiers."""
    path = r"C:\tmp\Conciliacion_E2E_7B5D2C91.xlsx"
    assert extract_batch_id(paths=[path]) == "E2E-7B5D2C91"
    assert extract_batch_id("✔ E2E-7B5D2C91-01 (100.00) ↔ pago 100.00") == "E2E-7B5D2C91"
    assert extract_batch_id("AUTOPILOT_BATCH_ID=flow-42\n") == "flow-42"


def test_parse_document_card_splits_status_id_and_amount():
    """Document cards expose the status family, identifier and amount separately."""
    matched = parse_document_card("✔ E2E-7B5D2C91-01 (1,917.50) ↔ pago 1,917.50 del 30/11/2026 [alta, 100 pts: monto]")
    pending = parse_document_card("⏳ Pendiente: E2E-7B5D2C91-02 · Proveedor Ficticio · 2,926.40 PEN")
    assert matched["kind"] == "matched" and matched["id"] == "E2E-7B5D2C91-01" and matched["amount"] == "1,917.50"
    assert pending["kind"] == "pending" and pending["id"] == "E2E-7B5D2C91-02" and pending["amount"] == "2,926.40"


def test_run_email_lists_and_keeps_reconciliation_attachment(tmp_path):
    """Reconciliation email shows KPIs, document cards, Excel download and a trailing footer."""
    report = tmp_path / "Conciliacion_E2E_7B5D2C91.xlsx"
    report.write_bytes(b"PK excel")
    paragraph = (
        "Facturas conciliadas: 2. Por revisar: 1. Pendientes de pago: 2. "
        "Pagos sin identificar: 1. Gastos bancarios: 0."
    )
    documents = [
        "✔ E2E-7B5D2C91-01 (41,682.75 USD) ↔ pago 41,682.75 USD del 10/12/2026 [alta, 100 pts: monto]",
        "⏳ Pendiente: E2E-7B5D2C91-02 · Proveedor · 2,926.40 PEN",
        "❓ Sin identificar: 8,654.90 del 30/11/2026 · TRANSF-99 · COMPROBANTE-99.txt",
    ]
    record = ActivityRecord(
        kind="run", title="Task", at=datetime(2026, 12, 2, 15, 57, tzinfo=timezone.utc),
        run_notification=RunNotification(
            state=RunState.DONE, module=RECONCILIATION_MODULE, language="es", task="Conciliar lote E2E",
            request="Conciliá facturas y comprobantes",
            answer="Detalle adicional del agente.",
            summary="ignored when metrics exist",
            metrics={"matched": 2, "review": 1, "pending": 2, "unidentified": 1, "bank": 0},
            azure_mirror="pending",
            documents=documents,
            batch_id="E2E-7B5D2C91",
            actions=2, failed_actions=0, files=[str(report)],
        ),
    )
    subject, plain, body, files = render_activity(record)
    dated = process_datetime_label("es", record.at.astimezone().strftime("%Y-%m-%d %H:%M"))
    assert f"Conciliador de Pagos · Lote E2E-7B5D2C91 · {dated.split(',')[0]}" in subject
    assert files == [report]
    assert "Conciliador de Pagos" in body and "Lote E2E-7B5D2C91" in body and dated in body
    assert "Resumen ejecutivo" in body and paragraph in body
    for content in (body, plain):
        assert "Completado parcialmente" in content and "El informe de Excel está listo" in content
        assert "sin repetir la conciliación" in content
    assert "Conciliadas" in body and "Por revisar" in body and ">2<" in body
    assert "Detalle de movimientos" in body and "E2E-7B5D2C91-01" in body and "41,682.75 USD" in body
    assert "Pago exacto 41,682.75 USD del 10/12/2026" in body
    assert "2,926.40 PEN" in body and "S/ 41,682.75" not in body
    assert "Descargar informe Excel" in body and report.name in body and report.as_uri() in body
    assert f"Descarga: {report.name}" in plain
    note = "También encontrarás este archivo en los adjuntos del correo."
    assert note in body
    assert body.index("Detalle de movimientos") < body.index("Descargar informe Excel")
    assert body.index("Descargar informe Excel") < body.index(note)
    assert body.index(note) < body.index("Solicitud")
    assert "<tr><td style='padding:0 0 12px'>" not in body
    assert "{theme[" not in body


def test_mirror_history_is_condensed_for_email_only():
    """A diagnostic email should explain business impact without pasting the tool log."""
    answer = "AUTOPILOT_AZURE_MIRROR=pending\nError executing tool retry_reconciliation_test_mirror: secret-details"
    note = RunNotification(state=RunState.DONE, language="es", request="Verifica mis informes", answer=answer,
                           actions=1, failed_actions=0)
    subject, plain, body, _ = render_activity(ActivityRecord(kind="run", title="Task", run_notification=note))
    assert "Actualización de informes" in subject and note.answer == answer
    for content in (plain, body):
        assert "El panel puede mostrar cifras anteriores" in content and "Actividad" in content
        assert "secret-details" not in content and "AUTOPILOT_" not in content


def test_advisory_failure_is_partial_even_with_verified_mirror():
    """The dashboard can be current while the advisory review still needs attention."""
    note = RunNotification(state=RunState.DONE, language="en", module=RECONCILIATION_MODULE, azure_mirror="confirmed",
                           answer="", actions=1, failed_actions=0,
                           pending_steps=extract_pending_steps("AUTOPILOT_PENDING_STEPS=foundry"))
    subject, plain, body, _ = render_activity(ActivityRecord(kind="run", title="Task", run_notification=note))
    assert "Partially completed" in subject
    for content in (plain, body):
        assert "automated review is incomplete" in content and "up to date" in content


def test_general_run_ignores_excel_attachment_cta(tmp_path):
    """General runs never show the reconciliation Excel download card."""
    report = tmp_path / "Conciliacion_E2E.xlsx"
    report.write_bytes(b"PK excel")
    record = ActivityRecord(
        kind="run", title="Task", at=datetime(2026, 12, 2, 15, 57, tzinfo=timezone.utc),
        run_notification=RunNotification(
            state=RunState.DONE, module=DEFAULT_EMAIL_MODULE, language="es",
            request="Resume el informe", answer="Hecho.",
            actions=1, failed_actions=0, files=[str(report)],
        ),
    )
    _subject, _plain, body, files = render_activity(record)
    assert files == []
    assert "Descargar informe Excel" not in body and report.name not in body


def test_delayed_delivery_rejects_modified_workbook(tmp_path):
    """A delayed send must never substitute a changed report for the approved one."""
    report = tmp_path / "changed.xlsx"
    report.write_bytes(b"changed")
    notifier = EmailNotifier()
    for paths in ([report], []):
        with pytest.raises(OSError, match="Approved workbook"):
            notifier._send_sync("owner@example.invalid", "subject", "body", None, paths, "0" * 64)


def test_send_sync_attaches_excel_bytes(tmp_path, monkeypatch):
    """SMTP payload includes the reconciliation workbook as a MIME attachment."""
    report = tmp_path / "Conciliacion_E2E.xlsx"
    report.write_bytes(b"PK report-bytes")
    sent: dict[str, object] = {}

    class FakeSMTP:
        """Capture the message that would leave over SMTP."""

        def __init__(self, *args, **kwargs):
            """Ignore host/port for the unit test."""

        def __enter__(self):
            """Return the fake session."""
            return self

        def __exit__(self, *args):
            """No cleanup."""
            return False

        def starttls(self, context=None):
            """No TLS handshake in the unit test."""

        def ehlo(self):
            """No SMTP greeting in the unit test."""

        @property
        def esmtp_features(self):
            """Advertise PLAIN so the real login branch is exercised."""
            return {"auth": "PLAIN"}

        def login(self, user, password):
            """Accept any credentials in the unit test."""

        def send_message(self, message):
            """Keep the built MIME tree for assertions."""
            sent["message"] = message

    monkeypatch.setattr("backend.integrations.notifier.smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr("backend.integrations.notifier.get_secret", lambda *_args, **_kwargs: "app-password")
    notifier = EmailNotifier()
    monkeypatch.setattr(notifier.settings, "smtp_user", "owner@example.test")
    monkeypatch.setattr(notifier.settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(notifier.settings, "smtp_port", 587)
    notifier._send_sync("owner@example.test", "subj", "plain", "<b>html</b>", [report])
    parsed = BytesParser(policy=policy.default).parsebytes(sent["message"].as_bytes())
    attachments = list(parsed.iter_attachments())
    assert len(attachments) == 1 and attachments[0].get_filename() == report.name
    assert attachments[0].get_content() == b"PK report-bytes"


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
