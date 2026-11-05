"""Crossing extracted documents with the user's own system (ERP invoices + bank movements in SQL Server views):
invoices from a table, validation of extracted invoices, voucher/movement de-duplication and source roles."""

import asyncio
import logging
from datetime import date
from decimal import Decimal

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.business import documents_server, flow_store, reconciliation

logger = logging.getLogger(__name__)

ERP_VIEW = [
    ["numero_factura", "ruc", "proveedor", "fecha_emision", "total", "moneda", "estado"],
    ["F001-000888", "20555123456", "Distribuidora Andina SAC", date(2026, 11, 3), Decimal("2340.00"), "PEN", "pendiente"],
    ["F001-000777", "20123456789", "Ferreteria Lima SAC", date(2026, 11, 4), Decimal("1250.40"), "PEN", "pendiente"],
    ["F002-004512", "20488877766", "Logistica Sur EIRL", date(2026, 10, 30), Decimal("1003.00"), "PEN", "pendiente"],
]
"""Rows as pyodbc returns them from ap.vw_facturas_para_conciliar (Decimal totals, date objects)."""

BANK_VIEW = [
    ["fecha", "monto", "descripcion", "referencia", "banco", "cuenta"],
    [date(2026, 11, 4), Decimal("2340.00"), "TRANSF. A DISTRIBUIDORA ANDINA SAC - PAGO F001-000888", "7781234", "BCP", "191"],
    [date(2026, 10, 31), Decimal("1003.00"), "TRANSF. LOGISTICA SUR EIRL", "6659912", "BCP", "191"],
    [date(2026, 11, 2), Decimal("25.00"), "COMISION MANTENIMIENTO DE CUENTA", "", "BCP", "191"],
]
"""Rows of ap.vw_movimientos_para_conciliar."""


def test_invoices_from_an_erp_view():
    """Each view row becomes an invoice with number, RUC, supplier, date, total and currency (Decimal and date accepted)."""
    invoices = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    first = invoices[0]
    assert [i.number for i in invoices] == ["F001-000888", "F001-000777", "F002-004512"]
    assert (first.tax_id, first.issuer, first.issued, first.total, first.currency) == ("20555123456", "Distribuidora Andina SAC", date(2026, 11, 3), 2340.0, "PEN")
    assert first.source == "ERP · F001-000888"
    with pytest.raises(ValueError):
        reconciliation.invoices_from_table([["fecha", "monto"], ["01/11/2026", "10"]], "x")


def test_extracted_invoices_are_validated_against_the_registry():
    """Number + total (or RUC) confirms; RUC + total confirms a misread number; anything else is not registered."""
    registered = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    exact = reconciliation.Invoice("F001-000777", None, "Ferreteria", "", "20123456789", "PEN", [1250.40], "mail-a")
    misread = reconciliation.Invoice("F0O1-OOO888", None, "Andina", "", "20555123456", "PEN", [2340.0], "mail-b")
    unknown = reconciliation.Invoice("HYTQ-TTAY", None, "SpaceX", "", "", "USD", [12.0], "mail-c")
    validated, missing = reconciliation.validate_invoices([exact, misread, unknown], registered)
    pairs = {v["extracted"].source: (v["registered"].number, v["reasons"]) for v in validated}
    assert pairs["mail-a"] == ("F001-000777", ["n° de factura", "monto", "RUC"])
    assert pairs["mail-b"][0] == "F001-000888" and set(pairs["mail-b"][1]) == {"monto", "RUC"}
    assert missing == [unknown]


def test_voucher_and_bank_movement_of_one_transfer_count_once():
    """The same reference and amount from the bank view and from an emailed voucher is one payment (the first wins)."""
    bank = reconciliation.payments_from_table(BANK_VIEW, "banco")
    voucher = reconciliation.Payment(2340.0, date(2026, 11, 4), "Pago factura F001-000888", "7781234", "comprobante", "voucher")
    unique = reconciliation.dedupe_payments(bank + [voucher])
    assert len(unique) == 3 and voucher not in unique
    no_reference = reconciliation.Payment(25.0, None, "otra comision", "", "egreso", "x")
    assert len(reconciliation.dedupe_payments(unique + [no_reference])) == 4


def test_erp_and_bank_reconcile_with_every_outcome():
    """ERP invoices vs bank movements: matched by reference, matched by amount and supplier, pending and unidentified."""
    invoices = reconciliation.invoices_from_table(ERP_VIEW, "ERP")
    payments = reconciliation.payments_from_table(BANK_VIEW, "banco")
    result = reconciliation.reconcile(invoices, payments)
    matched = {m["invoice"].number: m["confidence"] for m in result["matched"]}
    assert matched == {"F001-000888": "alta", "F002-004512": "media"}
    assert [i.number for i in result["pending"]] == ["F001-000777"]
    assert [p.amount for p in result["unidentified"]] == [25.0]


def test_sources_are_read_by_role(monkeypatch):
    """A database source with role 'invoices' yields invoices, with role 'payments' yields payments."""
    monkeypatch.setattr(documents_server, "read_database_table", lambda location: ERP_VIEW if "facturas" in location else BANK_VIEW)
    invoices, payments = documents_server.read_source({"kind": "database", "location": "sqlserver:Db.ap.vw_facturas", "label": "ERP", "role": "invoices"}, [])
    assert len(invoices) == 3 and payments == []
    invoices, payments = documents_server.read_source({"kind": "database", "location": "sqlserver:Db.ap.vw_movs", "label": "", "role": "payments"}, [])
    assert invoices == [] and len(payments) == 3


@pytest.mark.parametrize("target", ["Db.ap", "Db.ap.vw;drop table x", "Db.[ap].vw", "Db.ap.vw.extra"])
def test_sqlserver_source_names_are_strict(target):
    """Only <database>.<schema>.<object> with plain identifiers reaches SQL Server."""
    with pytest.raises(ToolError):
        documents_server.read_sqlserver_table(target)


def test_register_source_validates_role_and_reads_it_first(monkeypatch):
    """Unknown roles are refused; a source is read once before it is registered (so a typo fails right away)."""
    with pytest.raises(ToolError, match="role"):
        asyncio.run(documents_server.register_reconciliation_source("database", "sqlserver:Db.ap.vw", "", "budget"))

    def unreadable(source, entries):
        """Simulate a missing view."""
        raise ToolError("No pude leer Db.ap.nope en SQL Server")

    monkeypatch.setattr(documents_server, "read_source", unreadable)
    monkeypatch.setattr(documents_server, "open_flow", lambda: pytest.fail("must not register an unreadable source"))
    with pytest.raises(ToolError, match="No pude leer"):
        asyncio.run(documents_server.register_reconciliation_source("database", "sqlserver:Db.ap.nope", "", "invoices"))


def test_schema_tracks_source_roles_and_registry_outcomes():
    """Sources carry a role; matches can be validated / not_in_registry and point at the invoice source."""
    ddl = flow_store.SCHEMA_SQL
    assert "add column if not exists role" in ddl and "'payments', 'invoices'" in ddl
    assert "'validated', 'not_in_registry'" in ddl and "invoice_source_id uuid" in ddl
