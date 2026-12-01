"""Documents MCP server with Ignite API and Gemini mocked: ledger cache, reconciliation report, contracts, inbox."""

import logging
from datetime import date, timedelta

import openpyxl
import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.business import documents_server as docs
from mcp_servers.business import ignite_client

logger = logging.getLogger(__name__)

INVOICE = {"row_1": {"Numero_Factura": {"value": "F001-123"}, "Fecha_Factura": {"value": "01/10/2026"}, "Emisor": {"value": "Servicios Andinos SAC"},
                     "Importe_Total": {"value": "150.00"}, "IVA": {"value": "27.00"}, "Moneda": {"value": "PEN"}}}
"""Ignite API answer for an invoice."""

STATEMENT = {"row_1": {"Fecha_Movimiento": {"value": "05/10/2026"}, "Descripcion_Transaccion": {"value": "TRANSF SERVICIOS ANDINOS F001-123"},
                       "Retiro": {"value": "177.00"}, "Deposito": {"value": "NO_ENCONTRADO"}}}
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
    monkeypatch.setattr(docs.vision, "available", lambda: False)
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
    monkeypatch.setattr(docs.foundry_reconciliation, "review_candidates",
                        lambda cases: {"status": "disabled", "agent": "", "recommendations": []})
    return ws, calls


def test_classify_by_name():
    """Without Gemini, names and extensions decide the type."""
    assert docs.classify_by_name(docs.Path("Factura F001-123.pdf")) == "factura"
    assert docs.classify_by_name(docs.Path("estado de cuenta octubre.pdf")) == "estado_cuenta"
    assert docs.classify_by_name(docs.Path("voucher yape.jpg")) == "comprobante_pago"
    assert docs.classify_by_name(docs.Path("pagos.xlsx")) == "pagos_excel"
    assert docs.classify_by_name(docs.Path("IMG_2041.jpg")) == "imagen"


@pytest.mark.asyncio
async def test_extraction_is_cached_by_hash(env):
    """The same file is sent to Ignite API once; later calls use the ledger."""
    ws, calls = env
    path = ws / "factura1.pdf"
    path.write_bytes(b"%PDF-1 factura")
    first = await docs.extract_document(str(path))
    await docs.extract_document(str(path))
    assert "F001-123" in first and calls == [("factura1.pdf", "Invoice_Standard")]


@pytest.mark.asyncio
async def test_reconcile_payments_writes_excel_report(env):
    """An invoice and a statement that pays it produce a matched row in the Excel report (English unless asked for Spanish)."""
    ws, _ = env
    (ws / "factura.pdf").write_bytes(b"inv")
    (ws / "estado de cuenta.pdf").write_bytes(b"bank")
    text = await docs.reconcile_payments([str(ws / "factura.pdf")], [str(ws / "estado de cuenta.pdf")])
    assert "1 matched" in text and "0 invoices pending" in text
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Reconciliation_*.xlsx")))
    assert book.sheetnames == ["Executive summary", "Matched", "Review", "Pending invoices", "Unidentified payments", "Criteria"]
    assert book["Matched"]["A2"].value == "F001-123" and book["Matched"]["I1"].value == "Score" and isinstance(book["Matched"]["I2"].value, int)
    spanish = await docs.reconcile_payments(language="es")
    assert "1 conciliadas" in spanish and "0 facturas pendientes" in spanish
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Conciliacion_*.xlsx")))
    assert book.sheetnames == ["Resumen ejecutivo", "Conciliados", "Revisar", "Facturas pendientes", "Pagos sin identificar", "Criterios"]
    assert book["Conciliados"]["J2"].value in ("alta", "media")


@pytest.mark.asyncio
async def test_reconcile_payments_sends_review_candidates_to_foundry_and_reports_advice(env, monkeypatch):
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

    monkeypatch.setattr(docs.foundry_reconciliation, "review_candidates", fake_review)
    summary = await docs.reconcile_payments([str(invoice)], [str(receipt)], language="es")

    assert len(calls) == 1 and calls[0]["case_id"] == "review-1"
    assert "1 para revisar" in summary and "Revisión Foundry ejecutada con test-reconciliation-agent" in summary
    book = openpyxl.load_workbook(next((ws / "Reportes").glob("Conciliacion_*.xlsx")), data_only=True)
    assert book.sheetnames[0] == "Resumen ejecutivo"
    assert "Revisión Foundry" in book.sheetnames
    assert book["Revisión Foundry"]["A2"].value == "F001-123"
    assert book["Resumen ejecutivo"]["B10"].value.startswith("Revisión Foundry ejecutada")


@pytest.mark.asyncio
async def test_inbox_processes_new_files_once_and_registers_contracts(env):
    """New inbox files are processed (contract registered, invoice + statement reconciled), then ignored."""
    ws, _ = env
    inbox = ws / "Entrada"
    inbox.mkdir()
    (inbox / "factura F001-123.pdf").write_bytes(b"inv")
    (inbox / "estado de cuenta oct.pdf").write_bytes(b"bank")
    (inbox / "contrato de trabajo Ana.pdf").write_bytes(b"ctr")
    text = await docs.process_inbox()
    assert "Processed 3" in text and "contract registered" in text and "1 matched" in text
    assert await docs.process_inbox() == ""
    assert "Ana" in docs.contracts_list()


@pytest.mark.asyncio
async def test_contract_due_alerts_once_per_milestone(env):
    """A contract ending in 5 days triggers one alert, not repeated on the next check."""
    ws, _ = env
    (ws / "contrato de trabajo.pdf").write_bytes(b"ctr")
    await docs.register_contract(str(ws / "contrato de trabajo.pdf"), kind="laboral")
    first = docs.contracts_due(30)
    assert "vence" in first and "en 5 días" in first
    assert docs.contracts_due(30) == ""


def test_document_risks():
    """Extraction/analysis run alone (own APIs, nothing of the user changes); registries and reports are reversible writes."""
    assert resolve_risk(docs.READ) is Risk.READ
    assert resolve_risk(docs.REVERSIBLE_WRITE) is Risk.WRITE
