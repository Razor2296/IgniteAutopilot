"""Documents MCP server with Ignite API and Gemini mocked: ledger cache, reconciliation report, contracts, inbox."""

import json
import logging
from datetime import date, timedelta
from unittest.mock import MagicMock, Mock

import openpyxl
import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.business import documents, documents_server, ignite_client, ignite_search
from mcp_servers.business.conciliacion_pagos import tools as payment_tools

logger = logging.getLogger(__name__)

INVOICE = {"row_1": {"Numero_Factura": {"value": "F001-123"}, "Fecha_Factura": {"value": "01/10/2026"}, "Emisor": {"value": "Servicios Andinos SAC"},
                     "Descripcion": {"value": "Servicios"}, "Cantidad": {"value": "1"}, "Precio_Unitario": {"value": "150.00"},
                     "Importe_Total": {"value": "150.00"}, "IVA": {"value": "27.00"}, "Moneda": {"value": "PEN"}}}
"""Ignite API answer for an invoice."""

STATEMENT = {"row_1": {"Fecha_Movimiento": {"value": "05/10/2026"}, "Descripcion_Transaccion": {"value": "TRANSF SERVICIOS ANDINOS F001-123"},
                       "Retiro": {"value": "177.00"}, "Moneda": {"value": "PEN"}, "Deposito": {"value": "NO_ENCONTRADO"}}}
"""Ignite API answer for a bank statement."""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temp workspace, data dir, inbox and reports; Gemini off; Ignite API mocked by template."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(ws))
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AUTOPILOT_DOCUMENTS_INBOX", str(ws / "Entrada"))
    monkeypatch.setenv("AUTOPILOT_DOCUMENTS_REPORTS", str(ws / "Reportes"))
    monkeypatch.setenv("AUTOPILOT_REPORT_LANGUAGE", "en")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(documents.vision, "available", lambda: False)
    calls = []

    async def fake_extract(path, template):
        """Answer like Ignite API depending on the template."""
        calls.append((path.name, template))
        answers = {"Invoice_Standard": INVOICE, "Bank_Statement": STATEMENT,
                   "Payment_Receipt": {"row_1": {"Referencia_Pago": {"value": "PAGO-F001-123"},
                                                 "Fecha_Pago": {"value": "05/10/2026"}, "Monto_Total": {"value": "130.00"},
                                                 "Concepto": {"value": "Pago parcial factura F001-123"},
                                                 "Pagador": {"value": "Cliente Ejemplo SAC"}, "Beneficiario": {"value": "Servicios Andinos SAC"},
                                                 "Moneda": {"value": "PEN"}}},
                   "Employment_Contract": {"row_1": {"Nombre_Empleado": {"value": "Ana"}, "Nombre_Empleador": {"value": "Ignite SAC"},
                                                     "Fecha_Fin_Contrato": {"value": (date.today() + timedelta(days=5)).strftime("%d/%m/%Y")}}}}
        return {"extracted_info": answers.get(template, {})}

    monkeypatch.setattr(ignite_client, "extract", fake_extract)
    monkeypatch.setattr(payment_tools.foundry_reconciliation, "review_candidates",
                        lambda cases: {"status": "disabled", "agent": "", "recommendations": []})
    return ws, calls


def test_classify_by_name():
    """Without Gemini, names and extensions decide the type."""
    assert documents.classify_by_name(documents.Path("Factura F001-123.pdf")) == "factura"
    assert documents.classify_by_name(documents.Path("estado de cuenta octubre.pdf")) == "estado_cuenta"
    assert documents.classify_by_name(documents.Path("voucher yape.jpg")) == "comprobante_pago"
    assert documents.classify_by_name(documents.Path("pagos.xlsx")) == "pagos_excel"
    assert documents.classify_by_name(documents.Path("IMG_2041.jpg")) == "imagen"


@pytest.mark.asyncio
async def test_extraction_is_cached_by_hash(env):
    """The same file is sent to Ignite API once; later calls use the ledger."""
    ws, calls = env
    path = ws / "factura1.pdf"
    path.write_bytes(b"%PDF-1 factura")
    first = await documents.extract_document(str(path))
    await documents.extract_document(str(path))
    assert "F001-123" in first and calls == [("factura1.pdf", "Invoice_Standard")]


@pytest.mark.asyncio
async def test_extraction_refresh_returns_the_new_ignite_id(env, monkeypatch):
    """An explicit refresh sends the file again and caches the returned Ignite extraction ID."""
    ws, calls = env
    path = ws / "factura1.pdf"
    path.write_bytes(b"%PDF-1 factura")
    await documents.extract_document(str(path))
    original_extract = ignite_client.extract
    extraction_id = "e2556ef0-ac3c-4065-96ad-3b5fd501861d"

    async def extract_with_id(target, template):
        """Return a fresh result with the API's extraction identifier."""
        return {**await original_extract(target, template), "extraction_id": extraction_id}

    monkeypatch.setattr(ignite_client, "extract", extract_with_id)
    assert extraction_id in await documents.extract_document(str(path), refresh=True)
    assert extraction_id in await documents.extract_document(str(path))
    assert calls == [(path.name, "Invoice_Standard")] * 2


@pytest.mark.asyncio
async def test_reconcile_payments_refreshes_cached_invoice(env, reconciliation_sql):
    """An explicit reprocessing run calls Ignite again for the same invoice bytes."""
    ws, calls = env
    path = ws / "factura1.pdf"
    path.write_bytes(b"%PDF-1 factura")
    await documents.extract_document(str(path))

    await payment_tools.reconcile_payments(invoices=[str(path)], refresh_extractions=True)

    assert calls == [(path.name, "Invoice_Standard")] * 2


@pytest.mark.asyncio
async def test_failed_folder_extraction_preserves_progress_and_provider_errors(env, monkeypatch):
    """A failed fallback explains both failures and keeps earlier successful extractions."""
    ws, calls = env
    first = ws / "factura1.pdf"
    second = ws / "factura2.pdf"
    first.write_bytes(b"invoice one")
    second.write_bytes(b"invoice two")
    original_extract = ignite_client.extract

    async def extract(path, template):
        """Return the first invoice and simulate a primary outage on the second."""
        if path == second:
            raise ToolError("Ignite API no respondió a tiempo.")
        return await original_extract(path, template)

    async def gemini_failure(*args, **kwargs):
        """Simulate a transport timeout during fallback extraction."""
        raise ToolError("Gemini request failed during extract (ReadTimeout).")

    monkeypatch.setattr(ignite_client, "extract", extract)
    monkeypatch.setattr(documents.vision, "available", lambda: True)
    monkeypatch.setattr(documents.vision, "generate_json", gemini_failure)
    for _ in range(2):
        with pytest.raises(ToolError, match=r"factura2.pdf: Ignite API .* Gemini fallback: .*ReadTimeout"):
            await payment_tools.reconcile_payments([str(ws)])
    assert calls == [("factura1.pdf", "Invoice_Standard")]
    assert not list(ws.rglob("*.xlsx"))


@pytest.mark.asyncio
async def test_extractions_preserve_documents_from_another_ledger_snapshot(env):
    """Persisting a document from an earlier snapshot preserves newer documents and settlement metadata."""
    ws, _ = env
    invoice = ws / "factura.pdf"
    payment = ws / "estado de cuenta.pdf"
    invoice.write_bytes(b"invoice")
    payment.write_bytes(b"payment")
    earlier = documents.load_ledger()

    pending = await documents.process_file(invoice, "factura")
    documents.save_ledger({"manual_settlements": {"invoices": ["prior"], "payments": []}})
    counterpart = await documents.process_file(payment, "estado_cuenta", earlier)

    latest = documents.load_ledger()
    assert latest["documents"] == {pending["sha"]: pending, counterpart["sha"]: counterpart}
    assert latest["manual_settlements"]["invoices"] == ["prior"]


@pytest.fixture(autouse=True)
def shared_approval_store(request, monkeypatch):
    """Use the fixture transaction for both manual proposal and owner decision calls."""
    if "reconciliation_sql" not in request.fixturenames:
        yield
        return
    database = request.getfixturevalue("reconciliation_sql")
    payment_tools.flow_store.ensure_schema(database)
    database.execute("""insert into ignite_flow.approval_identities(alias,person_id,approval_level)
                        values ('one',gen_random_uuid(),'finance'), ('two',gen_random_uuid(),'finance')
                        on conflict (alias) do nothing""")
    class Connection:
        """Keep the module fixture's transaction open across tool calls."""
        def __getattr__(self, name):
            """Delegate to the test database."""
            return getattr(database, name)

        def close(self):
            """Leave cleanup to the owning fixture."""

    monkeypatch.setattr(payment_tools, "open_flow", Connection)
    with database.transaction(force_rollback=True):
        yield


async def approve_draft(summary):
    """Explicitly accept the synthetic offline draft before exercising settlement deduplication."""
    markers = dict(line.split("=", 1) for line in summary.splitlines() if line.startswith("AUTOPILOT_"))
    reference = markers["AUTOPILOT_RECONCILIATION_ID"]
    row, = json.loads(await payment_tools.reconciliation_status(reference, pending_only=True))
    assert row["pending_decision"]["call_id"] == markers["AUTOPILOT_APPROVAL_CALL"]
    assert not row["report_ready"] and not row["report_name"]
    first = await payment_tools.decide_reconciliation(reference, row["approval_call"], "approve", "Reviewed", "one")
    assert "AUTOPILOT_CONFIRMATION_REQUIRED=true" in first
    row, = json.loads(await payment_tools.reconciliation_status(reference, pending_only=True))
    result = await payment_tools.decide_reconciliation(reference, row["approval_call"], "approve", "Confirmed", "two")
    assert "approved" in result
    with pytest.raises(ToolError):
        await payment_tools.decide_reconciliation(reference, row["approval_call"], "reject", "Repeated")


@pytest.mark.asyncio
@pytest.mark.parametrize("invoice_first", [True, False])
async def test_reconciliation_matches_counterpart_arriving_in_later_batch(env, invoice_first, reconciliation_sql):
    """One-sided batches produce a report and match when the counterpart arrives later."""
    ws, calls = env
    invoice = ws / "factura.pdf"
    payment = ws / "estado de cuenta.pdf"
    invoice.write_bytes(b"invoice")
    payment.write_bytes(b"statement")
    invoice_args = {"invoices": [str(invoice)]}
    payment_args = {"payments": [str(payment)]}
    first_args, second_args = (invoice_args, payment_args) if invoice_first else (payment_args, invoice_args)

    summary = await payment_tools.reconcile_payments(**first_args)
    assert "0 matched" in summary
    first_report, = (ws / "Reportes").glob("Reconciliation_*.xlsx")
    book = openpyxl.load_workbook(first_report, read_only=True)
    try:
        sheet = book["Pending invoices" if invoice_first else "Unidentified payments"]
        assert sheet.max_row == 2
    finally:
        book.close()

    proposed = await payment_tools.reconcile_payments(**second_args)
    assert "1 matched" in proposed
    await approve_draft(proposed)
    assert len(calls) == 2
    assert len(list((ws / "Reportes").glob("Reconciliation_*.xlsx"))) == 2
    assert "1 matched" not in await payment_tools.reconcile_payments(**second_args)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reconcile_payments_writes_excel_report(env, reconciliation_sql):
    """An invoice and a statement that pays it produce a matched row in the Excel report (English unless asked for Spanish)."""
    ws, _ = env
    (ws / "factura.pdf").write_bytes(b"inv")
    (ws / "estado de cuenta.pdf").write_bytes(b"bank")
    text = await payment_tools.reconcile_payments([str(ws / "factura.pdf")], [str(ws / "estado de cuenta.pdf")])
    assert "1 matched" in text and "0 invoices pending" in text
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Reconciliation_*.xlsx")))
    assert book.sheetnames == ["Executive summary", "Matched", "Review", "Pending invoices", "Unidentified payments", "Criteria"]
    assert book["Matched"]["A2"].value == "F001-123" and book["Matched"]["I1"].value == "Score" and isinstance(book["Matched"]["I2"].value, int)
    book.close()
    await approve_draft(text)
    spanish = await payment_tools.reconcile_payments(language="es")
    assert "0 conciliadas" in spanish and "0 facturas pendientes" in spanish and "0 pagos sin identificar" in spanish
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Conciliacion_*.xlsx")))
    assert book.sheetnames == ["Resumen ejecutivo", "Conciliados", "Revisar", "Facturas pendientes", "Pagos sin identificar", "Criterios"]
    assert book["Conciliados"]["A2"].value is None
    assert "Facturas y pagos ya conciliados que se omitieron: 2." in spanish
    book.close()


@pytest.mark.asyncio
async def test_missing_cached_receipt_amount_is_recovered_from_label(env):
    """A missing Ignite field is repaired for the actual cached file, including its byte-identical copy."""
    ws, calls = env
    receipt = ws / "comprobante 02.txt"
    receipt.write_text("Referencia: AB-02\nMonto total: 2926.40\n", encoding="utf-8")
    sha = documents.file_hash(receipt)
    ledger = {"documents": {sha: {
        "sha": sha, "name": receipt.name, "type": "comprobante_pago",
        "rows": [{"Monto_Total": "NO_ENCONTRADO", "Referencia_Pago": "AB-02"}],
    }}}
    entry = await documents.process_file(receipt, ledger=ledger)
    assert payment_tools.ledger_payments([entry])[0].amount == 2926.40
    assert calls == []
    receipt.write_text("Monto total: 2926.40\nMonto total: 1900.00\n", encoding="utf-8")
    ambiguous = {"name": receipt.name, "type": "comprobante_pago", "rows": [{"Monto_Total": "NO_ENCONTRADO"}]}
    assert not payment_tools.fill_receipt_text_total(receipt, ambiguous)


@pytest.mark.asyncio
async def test_reconcile_recovers_cached_receipt_and_matches_invoice(env, reconciliation_sql):
    """A cached NO_ENCONTRADO amount recovered from the receipt text participates in matching."""
    ws, calls = env
    invoice = ws / "factura F001-123.txt"
    receipt = ws / "comprobante pago F001-123.txt"
    invoice.write_text("Factura F001-123\nImporte total: 150.00\n", encoding="utf-8")
    receipt.write_text(
        "Referencia de pago: PAGO-F001-123\nConcepto: Pago factura F001-123\nMonto total: 150.00\n",
        encoding="utf-8",
    )
    sha = documents.file_hash(receipt)
    ledger = documents.load_ledger()
    ledger["documents"][sha] = {
        "sha": sha, "name": receipt.name, "path": str(receipt), "type": "comprobante_pago",
        "rows": [{"Monto_Total": "NO_ENCONTRADO", "Referencia_Pago": "PAGO-F001-123",
                  "Concepto": "Pago factura F001-123", "Fecha_Pago": "05/10/2026", "Moneda": "PEN"}],
        "via": "ignite",
    }
    documents.save_ledger(ledger)

    summary = await payment_tools.reconcile_payments([str(invoice)], [str(receipt)], language="es")

    assert "1 conciliada" in summary and "0 facturas pendientes" in summary
    assert calls == [("factura F001-123.txt", "Invoice_Standard")]
    assert documents.load_ledger()["documents"][sha]["rows"][0]["Monto_Total"] == "150.00"


@pytest.mark.asyncio
async def test_unreadable_receipt_is_listed_when_amount_cannot_be_recovered(env, reconciliation_sql):
    """Receipts without a usable amount appear in the Excel instead of disappearing silently."""
    ws, _ = env
    invoice = ws / "factura.pdf"
    receipt = ws / "comprobante pago.pdf"
    invoice.write_bytes(b"inv")
    receipt.write_bytes(b"voucher without labelled total")
    sha = documents.file_hash(receipt)
    ledger = documents.load_ledger()
    ledger["documents"][sha] = {
        "sha": sha, "name": receipt.name, "path": str(receipt), "type": "comprobante_pago",
        "rows": [{"Monto_Total": "NO_ENCONTRADO", "Referencia_Pago": "SIN-MONTO"}],
        "via": "ignite",
    }
    documents.save_ledger(ledger)

    summary = await payment_tools.reconcile_payments([str(invoice)], [str(receipt)], language="es")

    assert "necesitan datos extraídos" in summary
    assert "1 facturas pendientes" in summary
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Conciliacion_*.xlsx")))
    try:
        assert "Falta información" in book.sheetnames
        assert book["Falta información"]["A2"].value == receipt.name
        assert "monto de pago verificado" in (book["Falta información"]["C2"].value or "")
    finally:
        book.close()


@pytest.mark.asyncio
async def test_reconcile_payments_counts_identical_files_once(env, reconciliation_sql):
    """Copies in both input folders reuse extraction and do not duplicate report rows."""
    ws, calls = env
    invoices, payments = ws / "Facturas", ws / "Pagos"
    invoices.mkdir()
    payments.mkdir()
    (invoices / "factura original.txt").write_bytes(b"synthetic invoice")
    (invoices / "factura copia.txt").write_bytes(b"synthetic invoice")
    (payments / "estado de cuenta original.txt").write_bytes(b"synthetic bank statement")
    (payments / "estado de cuenta copia.txt").write_bytes(b"synthetic bank statement")

    summary = await payment_tools.reconcile_payments([str(invoices)], [str(payments)])

    assert [template for _, template in calls] == ["Invoice_Standard", "Bank_Statement"]
    assert "1 matched" in summary and "0 invoices pending" in summary and "0 unidentified payments" in summary
    report = next((ws / "Reportes").glob("Reconciliation_*.xlsx"))
    book = openpyxl.load_workbook(report, read_only=True)
    try:
        assert list(book["Matched"].values)[1][0] == "F001-123"
        assert len(list(book["Matched"].values)) == 2
    finally:
        book.close()


@pytest.mark.asyncio
async def test_manual_reconciliation_skips_confirmed_items_after_reexport(env, monkeypatch, reconciliation_sql):
    """A new export with the same business evidence does not confirm the same settlement twice."""
    ws, calls = env
    monkeypatch.setitem(INVOICE["row_1"], "RFC_Emisor", {"value": "20123456789"})
    monkeypatch.setitem(STATEMENT["row_1"], "Referencia_Movimiento", {"value": "PAGO-F001-123"})
    invoice, payment = ws / "factura.pdf", ws / "estado de cuenta.pdf"
    invoice.write_bytes(b"first invoice export")
    payment.write_bytes(b"first statement export")
    draft = await payment_tools.reconcile_payments([str(invoice)], [str(payment)], str(ws / "first.xlsx"))
    assert "1 matched" in draft
    assert not documents.load_ledger().get("manual_settlements")
    await approve_draft(draft)

    invoice.write_bytes(b"new invoice export")
    payment.write_bytes(b"new statement export")
    summary = await payment_tools.reconcile_payments([str(invoice)], [str(payment)], str(ws / "second.xlsx"))
    assert "0 matched" in summary and "Already reconciled items skipped: 2." in summary
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_reconcile_payments_sends_review_candidates_to_foundry_and_reports_advice(env, monkeypatch, reconciliation_sql):
    """The local reconciliation path calls Foundry only for uncertain pairs and records advisory results in the report."""
    ws, _ = env
    invoice = ws / "factura F001-123.pdf"
    receipt = ws / "comprobante de transferencia parcial.pdf"
    invoice.write_bytes(b"synthetic invoice")
    receipt.write_bytes(b"synthetic receipt")
    calls = []

    def fake_review(cases):
        """Return a deterministic Foundry recommendation for the uncertain pair."""
        calls.extend(cases)
        return {"status": "completed", "agent": "test-reconciliation-agent", "recommendations": [{
            "case_id": "review-1", "recommendation": "review", "confidence": 0.9,
            "evidence": ["Invoice number appears in payment reference"],
            "concerns": ["Payment amount differs from invoice total"],
            "explanation": "The payment is partial and requires human confirmation.",
        }]}

    monkeypatch.setattr(payment_tools.foundry_reconciliation, "review_candidates", fake_review)
    summary = await payment_tools.reconcile_payments([str(invoice)], [str(receipt)], language="es")

    assert len(calls) == 1 and calls[0]["case_id"] == "review-1"
    assert "1 para revisar" in summary and "Revisión automática ejecutada con test-reconciliation-agent" in summary
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Conciliacion_*.xlsx")), data_only=True)
    assert book.sheetnames[0] == "Resumen ejecutivo"
    assert "Revisión automática" in book.sheetnames
    assert book["Revisión automática"]["A2"].value == "para revisar"
    assert book["Revisión automática"]["B2"].value == "F001-123"
    assert book["Resumen ejecutivo"]["B10"].value.startswith("Revisión automática ejecutada")


def test_advisory_write_failure_rolls_back_only_its_savepoint():
    """A failed optional Foundry write is raised after its savepoint closes, leaving the run transaction usable."""
    conn = MagicMock()
    write = Mock(side_effect=psycopg.errors.UndefinedTable)

    with pytest.raises(psycopg.errors.UndefinedTable):
        payment_tools.advisory_write(conn, write, {"service_name": "foundry"})

    write.assert_called_once_with(conn, {"service_name": "foundry"})
    conn.transaction.assert_called_once_with()
    assert conn.transaction.return_value.__exit__.call_args.args[0] is psycopg.errors.UndefinedTable


@pytest.mark.asyncio
async def test_inbox_processes_new_files_once_and_registers_contracts(env, reconciliation_sql):
    """New inbox files are processed (contract registered, invoice + statement reconciled), then ignored."""
    ws, _ = env
    inbox = ws / "Entrada"
    inbox.mkdir()
    (inbox / "factura F001-123.pdf").write_bytes(b"inv")
    (inbox / "estado de cuenta oct.pdf").write_bytes(b"bank")
    (inbox / "contrato de trabajo Ana.pdf").write_bytes(b"ctr")
    text = await documents_server.process_inbox()
    assert "Processed 3" in text and "contract registered" in text and "1 matched" in text
    assert await documents_server.process_inbox() == ""
    assert "Ana" in documents.contracts_list()


@pytest.mark.asyncio
async def test_contract_due_alerts_once_per_milestone(env):
    """A contract ending in 5 days triggers one alert, not repeated on the next check."""
    ws, _ = env
    (ws / "contrato de trabajo.pdf").write_bytes(b"ctr")
    await documents.register_contract(str(ws / "contrato de trabajo.pdf"), kind="laboral")
    first = documents.contracts_due(30)
    assert "vence" in first and "en 5 días" in first
    assert documents.contracts_due(30) == ""


def test_reviewer_assignments_split_first_vote_and_confirmation():
    """A reviewer sees an open proposal as a first vote and another person's approval as a confirmation."""
    waiting = {"id": "new", "approval_call": "call-new", "is_test": True, "matched": 10,
               "review": 0, "pending": 0, "unidentified": 0, "first_approver": "", "decision_items": []}
    saved = {**waiting, "id": "saved", "approval_call": "call-saved", "first_approver": "julian", "is_test": False}
    julian = payment_tools.reviewer_assignments([waiting, saved], "julian")
    razor = payment_tools.reviewer_assignments([waiting, saved], "razor")
    assert [item["reconciliation_id"] for item in julian["approve_or_reject"]] == ["new"]
    assert [item["reconciliation_id"] for item in julian["already_voted"]] == ["saved"]
    assert razor["confirm_or_reject"][0]["first_approver"] == "julian"
    assert [item["reconciliation_id"] for item in razor["approve_or_reject"]] == ["new"]


def test_document_risks():
    """Extraction/analysis run alone (own APIs, nothing of the user changes); registries and reports are reversible writes."""
    assert resolve_risk(documents.READ) is Risk.READ
    assert resolve_risk(documents.REVERSIBLE_WRITE) is Risk.WRITE


@pytest.mark.parametrize("available", [True, False])
def test_shared_search_uses_only_read_only_ignite_queries(monkeypatch, available):
    """Search neither bootstraps a payment schema nor needs existing payment tables."""
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.execute.return_value.fetchone.return_value = {"ok": available}
    connection.execute.return_value.fetchall.return_value = [{"content": "sample"}]
    monkeypatch.setattr(ignite_search, "database_url", lambda: "local")
    monkeypatch.setattr(ignite_search.psycopg, "connect", Mock(return_value=connection))
    assert ignite_search.search("[1]", 3) == ([{"content": "sample"}] if available else [])
    assert connection.read_only is True
    assert connection.execute.call_count == (3 if available else 2)
    assert all("ignite_flow" not in call.args[0] for call in connection.execute.call_args_list)
    if available:
        assert connection.execute.call_args.args[1] == ("[1]", "[1]", 3)
