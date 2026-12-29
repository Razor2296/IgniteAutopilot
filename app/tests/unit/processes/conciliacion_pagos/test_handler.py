"""Payment result parsing and handoff between scheduled steps."""

import logging

from backend.core.module_config import module_value
from backend.processes import registry
from backend.processes.conciliacion_pagos.handler import (
    ScheduledPass,
    extract_batch_id,
    extract_document_lines,
    extract_reconciliation_summary,
    extract_report_paths,
)

logger = logging.getLogger(__name__)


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


def test_scheduled_pass_does_not_reuse_prior_approval_or_batch():
    """A waiting proposal and a fresh pass must both prevent publication."""
    process = ScheduledPass()
    reference = "38a8ffba-0c67-4c64-b308-f18f67c48c37"
    step = "documents__reconcile_flow"
    publish = "mirror__publish_reconciliation_mirrors"
    process.observe(step, f"AUTOPILOT_RECONCILIATION_ID={reference}", True)
    assert process.arguments(publish) == {"run_id": reference}
    assert ScheduledPass().arguments(publish) is None
    process.observe(step, f"AUTOPILOT_RECONCILIATION_ID={reference}\nAUTOPILOT_AWAITING_APPROVAL=true", True)
    assert process.arguments(publish) is None


def test_only_registered_tools_can_select_process_notifications():
    """An unrelated tool with the same suffix must remain a general action."""
    assert "other__reconcile_flow" not in registry.BY_TOOL
    assert registry.notification_fields([{"status": "ok"}]) == {"module": registry.DEFAULT_EMAIL_MODULE}
    handler = registry.BY_TOOL["documents__reconcile_flow"]
    action, decision = handler.interpret("AUTOPILOT_PENDING_STEPS=azure", {})
    assert not decision
    fields = registry.notification_fields([action, {"status": "denied"}])
    assert fields["pending_steps"] == ["azure"]
    assert fields["module"] == module_value("notifier", "reconciliation_module", use_case="conciliacion_pagos")


def test_publication_requires_a_reference_even_without_mail_tags(monkeypatch):
    """Removing an email tag must never cause an unscoped publication."""
    step = "mirror__publish_reconciliation_mirrors"
    monkeypatch.setattr(registry.BY_TOOL[step], "TOOLS", frozenset())
    assert registry.scheduled_passes([step])[step].arguments(step) is None
