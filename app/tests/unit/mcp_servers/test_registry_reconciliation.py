"""Crossing extracted documents with the user's own system (ERP invoices + bank movements in SQL Server views):
invoices from a table, validation of extracted invoices, voucher/movement de-duplication and source roles."""

import asyncio
import logging
from datetime import date
from decimal import Decimal

import openpyxl
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.core.settings import get_settings
from backend.processes.conciliacion_pagos.settings import payment_settings
from mcp_servers.business.conciliacion_pagos import flow_store, reconciliation
from mcp_servers.business.conciliacion_pagos import tools as payment_tools

logger = logging.getLogger(__name__)

ERP_VIEW = [
    ["numero_factura", "ruc", "proveedor", "fecha_emision", "total", "moneda", "estado", "factura_id"],
    ["F001-000888", "20555123456", "Distribuidora Andina SAC", date(2026, 11, 3), Decimal("2340.00"), "PEN", "pendiente", 1],
    ["F001-000777", "20123456789", "Ferreteria Lima SAC", date(2026, 11, 4), Decimal("1250.40"), "PEN", "pendiente", 2],
    ["F002-004512", "20488877766", "Logistica Sur EIRL", date(2026, 10, 30), Decimal("1003.00"), "PEN", "pendiente", 4],
]
"""Rows as pyodbc returns them from rpt.rpt_facturas_para_conciliar (Decimal totals, date objects, primary key last)."""

BANK_VIEW = [
    ["fecha", "monto", "descripcion", "referencia", "banco", "cuenta", "tipo", "movimiento_id", "moneda"],
    [date(2026, 11, 4), Decimal("2340.00"), "TRANSF. A DISTRIBUIDORA ANDINA SAC - PAGO F001-000888", "7781234", "BCP", "191", "egreso", 1, "PEN"],
    [date(2026, 10, 31), Decimal("1003.00"), "TRANSF. LOGISTICA SUR EIRL", "6659912", "BCP", "191", "egreso", 3, "PEN"],
    [date(2026, 11, 2), Decimal("25.00"), "COMISION MANTENIMIENTO DE CUENTA", "", "BCP", "191", "egreso", 4, "PEN"],
]
"""Rows of rpt.rpt_movimientos_para_conciliar (outgoing movements with their stated direction, primary key last)."""

TODAY = date(2026, 11, 5)
"""Fixed 'today' for the future-date rule."""


def test_invoices_from_an_erp_view():
    """Each view row becomes an invoice with number, RUC, supplier, date, total and currency (Decimal and date accepted)."""
    invoices = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    first = invoices[0]
    assert [i.number for i in invoices] == ["F001-000888", "F001-000777", "F002-004512"]
    assert (first.tax_id, first.issuer, first.issued, first.total, first.currency) == ("20555123456", "Distribuidora Andina SAC", date(2026, 11, 3), 2340.0, "PEN")
    assert first.source == "ERP · F001-000888"
    with pytest.raises(ValueError):
        reconciliation.invoices_from_table([["fecha", "monto"], ["01/11/2026", "10"]], "x")


def test_extracted_invoices_are_validated_against_the_registry(reconciliation_sql):
    """Number + total (or RUC) confirms; RUC + total confirms a misread number; anything else is not registered."""
    registered = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    exact = reconciliation.Invoice("F001-000777", None, "Ferreteria", "", "20123456789", "PEN", [1250.40], "mail-a")
    misread = reconciliation.Invoice("F0O1-OOO888", None, "Andina", "", "20555123456", "PEN", [2340.0], "mail-b")
    unknown = reconciliation.Invoice("HYTQ-TTAY", None, "SpaceX", "", "", "USD", [12.0], "mail-c")
    validated, missing = reconciliation.validate_invoices([exact, misread, unknown], registered)
    pairs = {v["extracted"].source: (v["registered"].number, v["reasons"]) for v in validated}
    assert pairs["mail-a"] == ("F001-000777", ["invoice number", "amount", "tax ID"])
    assert pairs["mail-b"][0] == "F001-000888" and set(pairs["mail-b"][1]) == {"amount", "tax ID"}
    assert missing == [unknown]


def test_voucher_and_bank_movement_of_one_transfer_count_once():
    """The same reference and amount from the bank view and from an emailed voucher is one payment (the first wins)."""
    bank = reconciliation.payments_from_table(BANK_VIEW, "banco")
    voucher = reconciliation.Payment(2340.0, date(2026, 11, 4), "Pago factura F001-000888", "7781234", "comprobante", "voucher")
    unique = reconciliation.dedupe_payments(bank + [voucher])
    assert len(unique) == 3 and voucher not in unique
    no_reference = reconciliation.Payment(25.0, None, "otra comision", "", "egreso", "x")
    assert len(reconciliation.dedupe_payments(unique + [no_reference])) == 4


def test_erp_and_bank_reconcile_with_every_outcome(reconciliation_sql):
    """ERP invoices vs bank movements: matched by reference, matched by amount and supplier, pending, and the account
    maintenance commission as a bank charge (outgoing, as the view states), not an unidentified payment."""
    invoices = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    payments = reconciliation.payments_from_table(BANK_VIEW, "banco")
    assert {p.direction for p in payments} == {"egreso"}
    result = reconciliation.reconcile(invoices, payments, today=TODAY, bank_charge_words=payment_settings().bank_charge_keywords or None)
    matched = {m["invoice"].number: (m["confidence"], m["score"]) for m in result["matched"]}
    assert matched == {"F001-000888": ("high", 100), "F002-004512": ("medium", 65)}
    assert [i.number for i in result["pending"]] == ["F001-000777"]
    assert result["unidentified"] == [] and [(p.amount, p.direction) for p in result["bank_charges"]] == [(25.0, "egreso")]


def test_direction_comes_from_the_column_when_there_is_one():
    """A stated direction wins over the sign; without the column the sign decides; unknown values fall back to the sign."""
    rows = [["fecha", "monto", "descripcion", "tipo"], ["01/11/2026", "50", "x", "Cargo"], ["01/11/2026", "-20", "y", "?"],
            ["01/11/2026", "30", "z", "abono"]]
    assert [p.direction for p in reconciliation.payments_from_table(rows, "b")] == ["egreso", "egreso", "ingreso"]
    assert [p.direction for p in reconciliation.payments_from_table([r[:3] for r in rows], "b")] == ["ingreso", "egreso", "ingreso"]


def test_future_dated_payments_go_to_review_unless_allowed(reconciliation_sql):
    """A payment dated after today never confirms a match automatically; the rule can be lifted on request."""
    invoice = reconciliation.Invoice("F001-000901", date(2026, 11, 5), "Distribuidora Andina SAC", "", "", "PEN", [590.0], "ERP")
    payment = reconciliation.Payment(590.0, date(2026, 11, 7), "PAGO F001-000901 ANDINA", "7790345", "egreso", "banco", currency="PEN")
    held = reconciliation.reconcile([invoice], [payment], today=TODAY)
    assert held["matched"] == [] and held["review"][0]["reasons"][-1] == reconciliation.FUTURE_PAYMENT_REASON
    allowed = reconciliation.reconcile([invoice], [payment], today=TODAY, allow_future=True)
    assert [m["invoice"].number for m in allowed["matched"]] == ["F001-000901"]


def test_bank_charges_are_recognized_by_the_configured_words(monkeypatch, reconciliation_sql):
    """Recognize configured bank charges and keep unrelated movements unidentified."""
    charges = [
        reconciliation.Payment(10.0, TODAY, text, "", "egreso", "b", currency="PEN")
        for text in ("COMISION MANTENIMIENTO DE CUENTA", "ITF 0.005%", "Intereses por sobregiro")
    ]
    transfer = reconciliation.Payment(10.0, TODAY, "TRANSF. A DISTRIBUIDORA ANDINA SAC", "", "egreso", "b", currency="PEN")
    result = reconciliation.reconcile([], charges + [transfer])
    assert result["bank_charges"] == charges and result["unidentified"] == [transfer]
    assert reconciliation.reconcile([], charges, bank_charge_words=[])["unidentified"] == charges
    monkeypatch.setenv("AUTOPILOT_BANK_CHARGE_KEYWORDS", "seguro desgravamen")
    get_settings.cache_clear()
    insurance = reconciliation.Payment(10.0, TODAY, "SEGURO DESGRAVAMEN NOV", "", "egreso", "b", currency="PEN")
    result = reconciliation.reconcile([], [insurance], bank_charge_words=payment_settings().bank_charge_keywords or None)
    assert result["bank_charges"] == [insurance]


def test_report_is_english_with_scores_and_criteria_and_spanish_on_request(tmp_path, reconciliation_sql):
    """The workbook carries the numeric score, the reasons and a Criteria sheet; Spanish only when asked for."""
    invoices = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    result = reconciliation.reconcile(invoices, reconciliation.payments_from_table(BANK_VIEW, "banco"), today=TODAY,
                                      bank_charge_words=payment_settings().bank_charge_keywords or None)
    book = openpyxl.load_workbook(payment_tools.write_report(result, tmp_path / "en.xlsx", language="en"))
    assert book.sheetnames == ["Executive summary", "Matched", "Review", "Pending invoices", "Unidentified payments", "Bank charges", "Criteria"]
    header = [c.value for c in book["Matched"][1]]
    row = {header[i]: c.value for i, c in enumerate(book["Matched"][2])}
    assert row["Score"] == 100 and row["Confidence"] == "high" and "invoice number" in row["Reasons"]
    assert book["Bank charges"]["C2"].value == "outgoing"
    assert any(str(c.value).startswith(">= 50") for c in book["Criteria"]["B"])
    book = openpyxl.load_workbook(payment_tools.write_report(result, tmp_path / "es.xlsx", language="es"))
    assert book.sheetnames == ["Resumen ejecutivo", "Conciliados", "Revisar", "Facturas pendientes", "Pagos sin identificar", "Gastos bancarios", "Criterios"]
    assert book["Conciliados"]["J2"].value == "alta" and "n° de factura" in book["Conciliados"]["K2"].value
    assert book["Gastos bancarios"]["C2"].value == "egreso"


def test_sources_are_read_by_role(monkeypatch):
    """A database source with role 'invoices' yields invoices, with role 'payments' yields payments."""
    monkeypatch.setattr(payment_tools, "read_database_table", lambda location: ERP_VIEW if "facturas" in location else BANK_VIEW)
    invoices, payments = payment_tools.read_source({"kind": "database", "location": "sqlserver:Db.ap.vw_facturas", "label": "ERP", "role": "invoices"}, [])
    assert len(invoices) == 3 and payments == []
    invoices, payments = payment_tools.read_source({"kind": "database", "location": "sqlserver:Db.ap.vw_movs", "label": "", "role": "payments"}, [])
    assert invoices == [] and len(payments) == 3


@pytest.mark.parametrize("target", ["Db.ap", "Db.ap.vw;drop table x", "Db.[ap].vw", "Db.ap.vw.extra"])
def test_sqlserver_source_names_are_strict(target):
    """Only <database>.<schema>.<object> with plain identifiers reaches SQL Server."""
    with pytest.raises(ToolError):
        payment_tools.read_sqlserver_table(target)


def test_register_source_validates_role_and_reads_it_first(monkeypatch):
    """Unknown roles are refused; a source is read once before it is registered (so a typo fails right away)."""
    with pytest.raises(ToolError, match="role"):
        asyncio.run(payment_tools.register_reconciliation_source("database", "sqlserver:Db.ap.vw", "", "budget"))

    def unreadable(source, entries):
        """Simulate a missing view."""
        raise ToolError("No pude leer Db.ap.nope en SQL Server")

    monkeypatch.setattr(payment_tools, "read_source", unreadable)
    monkeypatch.setattr(payment_tools, "open_flow", lambda: pytest.fail("must not register an unreadable source"))
    with pytest.raises(ToolError, match="No pude leer"):
        asyncio.run(payment_tools.register_reconciliation_source("database", "sqlserver:Db.ap.nope", "", "invoices"))


def test_schema_tracks_source_roles_and_registry_outcomes():
    """Sources carry a role; matches can be validated / not_in_registry and point at the invoice source."""
    ddl = flow_store.SCHEMA_SQL
    assert "add column if not exists role" in ddl and "'payments', 'invoices'" in ddl
    assert "'validated', 'not_in_registry'" in ddl and "invoice_source_id uuid" in ddl
