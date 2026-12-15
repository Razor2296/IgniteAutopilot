"""Regression coverage for required fields and file-scoped reconciliation corrections."""

import logging
from datetime import date
from unittest.mock import MagicMock, Mock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.business import documents_server, flow_store, reconciliation

logger = logging.getLogger(__name__)


def test_parenthesized_currency_from_ignite_matches_explicit_bank_currency():
    """The production Ignite label SOLES (PEN) resolves to the same code as the bank."""
    assert reconciliation.currency_code("SOLES (PEN)") == reconciliation.currency_code("PEN") == "PEN"


@pytest.mark.parametrize("missing", ["payment_date", "invoice_line"])
def test_missing_required_fields_prevent_confirmation(missing, reconciliation_sql):
    """An exact amount and reference cannot turn incomplete extraction data into a match."""
    row = {"Numero_Factura": "F001-123", "Fecha_Factura": "01/10/2025", "Emisor": "Supplier",
           "Moneda": "PEN", "Descripcion": "Service", "Cantidad": "1", "Precio_Unitario": "100", "Importe_Total": "100"}
    if missing == "invoice_line":
        row["Cantidad"] = "NO_ENCONTRADO"
    invoice = reconciliation.invoice_from_rows([row], "invoice.pdf", require_line_items=True)
    paid = None if missing == "payment_date" else date(2025, 10, 2)
    payment = reconciliation.Payment(100, paid, "Supplier F001-123", "F001-123", "egreso", "bank.csv", currency="PEN")

    result = reconciliation.reconcile([invoice], [payment], today=date(2025, 10, 3))

    assert not result["matched"]
    assert len(result["review"]) == 1
    assert reconciliation.MISSING_REQUIRED_FIELDS in result["review"][0]["reasons"]


def test_header_carrier_rows_do_not_block_complete_line_items(reconciliation_sql):
    """Ignite header/summary carriers without a line description are ignored for required-field checks."""
    rows = [
        {"Numero_Factura": "F003-00009184", "Fecha_Factura": "03/12/2026", "Emisor": "Editorial",
         "Moneda": "SOLES (PEN)", "Descripcion": "NO_ENCONTRADO", "Cantidad": "1",
         "Precio_Unitario": "NO_ENCONTRADO", "Importe_Total": "NO_ENCONTRADO",
         "Subtotal": "54010.00", "IVA": "9721.80"},
        {"Numero_Factura": "F003-00009184", "Fecha_Factura": "03/12/2026", "Emisor": "Editorial",
         "Moneda": "SOLES (PEN)", "Descripcion": "Impresión de Memoria Institucional",
         "Cantidad": "500.00", "Precio_Unitario": "24.50", "Importe_Total": "12250.00",
         "Subtotal": "NO_ENCONTRADO", "IVA": "NO_ENCONTRADO"},
        {"Numero_Factura": "F003-00009184", "Fecha_Factura": "03/12/2026", "Emisor": "Editorial",
         "Moneda": "SOLES (PEN)", "Descripcion": "Revista Científica",
         "Cantidad": "1000.00", "Precio_Unitario": "11.80", "Importe_Total": "11800.00",
         "Subtotal": "NO_ENCONTRADO", "IVA": "NO_ENCONTRADO"},
    ]
    invoice = reconciliation.invoice_from_rows(rows, "factura.pdf", require_line_items=True)
    payment = reconciliation.Payment(
        63731.8, date(2026, 12, 3), "Editorial F003-00009184", "TEST-E2E-F003-00009184",
        "egreso", "bank.csv", currency="PEN",
    )

    result = reconciliation.reconcile([invoice], [payment], today=date(2026, 12, 7))

    assert invoice.lines == 2 and not invoice.missing_required_fields
    assert 54010.0 in invoice.amounts and 63731.8 in invoice.amounts
    assert result["matched"][0]["invoice"] is invoice


def test_optional_extraction_fields_keep_line_complete_but_missing_header_requires_review(reconciliation_sql):
    """Keep the line valid and send a candidate with missing invoice date and currency to review."""
    row = {
        "Numero_Factura": "F001-123", "Fecha_Factura": "NO_ENCONTRADO", "Emisor": "NO_ENCONTRADO",
        "Moneda": "NO_ENCONTRADO", "Codigo_Item": "NO_ENCONTRADO", "Subtotal": "NO_ENCONTRADO",
        "IVA": "NO_ENCONTRADO", "Total_Factura": "NO_ENCONTRADO", "Receptor": "NO_ENCONTRADO",
        "Descripcion": "Servicio de transporte", "Cantidad": "2", "Precio_Unitario": "50", "Importe_Total": "100",
    }
    invoice = reconciliation.invoice_from_rows([row], "factura.pdf", require_line_items=True)
    payment = reconciliation.Payment(100, date(2025, 10, 2), "Pago F001-123", "F001-123", "egreso",
                                     "bank.csv", currency="PEN")

    result = reconciliation.reconcile([invoice], [payment], today=date(2025, 10, 3))

    assert not invoice.missing_required_fields and invoice.amounts == [100.0]
    assert invoice.issued is None and invoice.issuer == "" and invoice.currency == ""
    assert not result["matched"] and result["review"][0]["invoice"] is invoice
    assert reconciliation.MISSING_REQUIRED_FIELDS in result["review"][0]["reasons"]


def test_valid_payment_is_matched_before_a_higher_scoring_incomplete_candidate(reconciliation_sql):
    """A missing-date candidate cannot claim the invoice before a complete payment."""
    invoice = reconciliation.Invoice("F001-123", date(2025, 10, 1), "Supplier", "", "1", "PEN", [100], "invoice.pdf")
    incomplete = reconciliation.Payment(100, None, "Supplier F001-123", "F001-123", "egreso", "unclear.csv", currency="PEN")
    complete = reconciliation.Payment(100, date(2025, 10, 2), "Bank transfer Supplier", "different", "egreso", "bank.csv", currency="PEN")

    result = reconciliation.reconcile([invoice], [incomplete, complete], today=date(2025, 10, 3))

    assert result["matched"][0]["payment"] is complete


@pytest.mark.parametrize(("currency", "direction"), [("USD", "egreso"), ("PEN", "ingreso")])
def test_wrong_currency_and_incoming_payments_never_settle_payables(currency, direction, reconciliation_sql):
    """A matching reference and amount cannot override currency or direction."""
    invoice = reconciliation.Invoice("F001-123", date(2025, 10, 1), "Supplier", "", "1", "PEN", [100], "invoice.pdf")
    payment = reconciliation.Payment(100, date(2025, 10, 2), "Supplier", "F001-123", direction, "bank.csv", currency=currency)

    result = reconciliation.reconcile([invoice], [payment])

    assert result["matched"] == []
    assert result["pending"] == [invoice]


@pytest.mark.parametrize(("currency", "issued"), [("", date(2025, 10, 1)), ("PEN", None)])
def test_invoice_without_currency_or_date_requires_review(currency, issued, reconciliation_sql):
    """Even exact payment evidence requires an explicit invoice currency and date."""
    invoice = reconciliation.Invoice("F001-123", issued, "Supplier", "", "1", currency, [100], "invoice.pdf")
    payment = reconciliation.Payment(100, date(2025, 10, 2), "Supplier F001-123", "F001-123", "egreso", "bank", currency="PEN")
    result = reconciliation.reconcile([invoice], [payment])
    assert not result["matched"]
    assert result["review"][0]["reasons"][-1] == reconciliation.MISSING_REQUIRED_FIELDS


def test_tied_payment_candidates_require_review(reconciliation_sql):
    """Two same-score transfers leave the invoice for review regardless of input order."""
    invoice = reconciliation.Invoice("F001-123", date(2025, 10, 1), "Supplier", "", "1", "PEN", [100], "invoice.pdf")
    payments = [reconciliation.Payment(100, date(2025, 10, 2), "Supplier F001-123", ref, "egreso", "bank.csv", currency="PEN")
                for ref in ("ONE", "TWO")]

    result = reconciliation.reconcile([invoice], payments)

    assert result["matched"] == []
    assert "ambiguous payment candidates" in result["review"][0]["reasons"]


def test_unpaired_invoice_without_amounts_is_not_awaiting_payment(reconciliation_sql):
    """An invoice with no matchable amount is incomplete, not an unpaid payable."""
    invoice = reconciliation.Invoice("F001-123", date(2025, 10, 1), "Supplier", "", "1", "PEN", [], "invoice.pdf")

    result = reconciliation.reconcile([invoice], [])

    assert not result["pending"]
    assert result["incomplete"] == [{"invoice": invoice}]


def test_optional_header_no_encontrado_still_leaves_an_unpaid_invoice_pending(reconciliation_sql):
    """Optional header gaps do not send a complete line-item invoice to the incomplete bucket."""
    invoice = reconciliation.Invoice("", None, "", "", "", "", [100], "invoice.pdf")

    result = reconciliation.reconcile([invoice], [])

    assert result["pending"] == [invoice]
    assert result["incomplete"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", [False, True], ids=["desktop", "managed-identity"])
async def test_single_invoice_rerun_does_not_record_unrelated_payments(tmp_path, monkeypatch, reconciliation_sql, cloud):
    """The scoped run replaces the target invoice result and leaves the batch and unrelated payments alone."""
    invoice_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    documents = [
        {"id": invoice_id, "batch_id": "batch-1", "file_name": "invoice.pdf", "doc_kind": "factura",
         "extraction_revision": "rev-1", "rows": [{"Numero_Factura": "F001-123", "Fecha_Factura": "01/10/2025", "Emisor": "Supplier",
                   "Moneda": "PEN", "Importe_Total": "100"}]},
        {"id": "payment", "file_name": "statement.pdf", "doc_kind": "estado_cuenta",
         "rows": [{"Fecha_Movimiento": "02/10/2025", "Retiro": "200", "Referencia_Movimiento": "OTHER-987"}]},
    ]
    get_documents = Mock(return_value=documents)
    settled = Mock(return_value=(set(), set()))
    events = Mock()
    save = events.save
    save.return_value = "correction-run"
    events.mirror.return_value = {"correction-run"}
    close = Mock()
    monkeypatch.setattr(flow_store, "list_sources", Mock(return_value=[]))
    monkeypatch.setattr(flow_store, "invoice_reconciliation_scope", Mock(return_value={
        "document_id": invoice_id, "document_ids": [invoice_id], "batch_id": "batch-1",
    }))
    monkeypatch.setattr(flow_store, "pending_blob_documents", Mock(return_value=[]))
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", Mock(return_value=[]))
    monkeypatch.setattr(flow_store, "reconcilable_documents", get_documents)
    monkeypatch.setattr(flow_store, "matched_identities", settled)
    monkeypatch.setattr(flow_store, "save_run", save)
    monkeypatch.setattr(flow_store, "close_batch", close)
    monkeypatch.setattr(documents_server, "default_report", lambda *_: tmp_path / "report.xlsx")
    mirror = documents_server.reconciliation_mirror
    monkeypatch.setattr(mirror, "enabled", lambda: True)
    monkeypatch.setenv(mirror.MANAGED_IDENTITY_ENDPOINT_ENV, "https://identity.invalid" if cloud else "")
    monkeypatch.setattr(mirror, "_wake_database", Mock())
    monkeypatch.setattr(documents_server.reconciliation_mirror, "publish_pending", events.mirror)
    conn = reconciliation_sql

    summary = await documents_server.reconcile_in_flow(conn, None, {"documents": {}}, invoice_document_id=invoice_id)

    get_documents.assert_called_once_with(conn, "batch-1", invoice_document_id=invoice_id, invoice_document_ids=[invoice_id])
    assert settled.call_args.kwargs == {"invoice_document_ids": [invoice_id]}
    _, run, _, matches, completed = save.call_args.args
    assert run["supersede_invoice_document_id"] == invoice_id
    assert run["report_ready"] is True
    assert run["report_path"] == str(tmp_path / "report.xlsx")
    assert [(m["outcome"], m["invoice_document_id"]) for m in matches] == [("pending", invoice_id)]
    assert completed == [invoice_id]
    close.assert_not_called()
    if cloud:
        assert [call[0] for call in events.mock_calls] == ["save", "mirror"]
        events.mirror.assert_called_once_with(conn, run_id="correction-run")
        assert "AUTOPILOT_AZURE_MIRROR=confirmed" in summary
    else:
        events.mirror.assert_not_called()
        assert "AUTOPILOT_AZURE_MIRROR=pending" in summary


def test_save_run_supersedes_old_outcomes_before_inserting_new_ones(monkeypatch):
    """The old match releases its active identity inside the same transaction as the replacement."""
    conn = MagicMock()
    conn.execute.return_value.fetchone.side_effect = [{"id": "new-run"}, {"revision": "rev-1"}]
    invoice_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    match = {"outcome": "pending", "invoice_document_id": invoice_id}

    monkeypatch.setattr(flow_store, "invoice_reconciliation_scope", Mock(return_value={"document_id": invoice_id}))
    run = {"status": "done", "supersede_invoice_document_id": invoice_id, "invoice_revision": "rev-1"}
    saved = flow_store.save_run(conn, run, [], [match])

    assert saved == "new-run"
    calls = conn.execute.call_args_list
    assert "insert into ignite_flow.reconciliation_runs" in calls[0].args[0]
    assert "set superseded_by_run_id" in calls[2].args[0]
    assert calls[2].args[1] == ("new-run", [invoice_id])
    assert "insert into ignite_flow.reconciliation_matches" in calls[3].args[0]


def test_stale_correction_never_supersedes_an_existing_result():
    """A concurrent extraction revision change invalidates the correction transaction."""
    conn = MagicMock()
    conn.execute.return_value.fetchone.side_effect = [{"id": "new-run"}, {"revision": "rev-2"}]
    invoice_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    run = {"status": "done", "supersede_invoice_document_id": invoice_id, "invoice_revision": "rev-1"}

    with pytest.raises(RuntimeError, match="extraction changed"):
        flow_store.save_run(conn, run, [], [{"outcome": "pending", "invoice_document_id": invoice_id}])

    assert len(conn.execute.call_args_list) == 2
    assert conn.transaction.return_value.__exit__.call_args.args[0] is RuntimeError


def test_report_cannot_overwrite_an_existing_file(tmp_path):
    """An output collision preserves the original content."""
    target = tmp_path / "report.xlsx"
    target.write_bytes(b"existing data")

    with pytest.raises(ToolError, match="already exists"):
        documents_server.write_report(reconciliation.reconcile([], []), target)

    assert target.read_bytes() == b"existing data"


def test_truncated_database_source_is_not_used_for_matching(monkeypatch):
    """A bounded read with one extra row detects truncation instead of returning a partial snapshot."""
    monkeypatch.setattr(documents_server, "SOURCE_ROW_LIMIT", 1)
    assert documents_server.complete_source_rows(["Amount"], [[100]]) == [["Amount"], [100]]

    with pytest.raises(ToolError, match="exceeds"):
        documents_server.complete_source_rows(["Amount"], [[100], [200]])
