"""Payment reconciliation: amount/date parsing, invoice aggregation and one-to-one matching."""

import logging
from datetime import date

import pytest

from mcp_servers.business import reconciliation as rec

logger = logging.getLogger(__name__)


def test_discounted_line_amount_and_legacy_alias():
    """The net item amount cannot replace the stated invoice total or the unit price."""
    row = {"Importe_Individual": "432.00", "Importe_Total": "480.00", "Precio_Unitario": "480.00", "Total_Factura": "5,002.00",
           "Fecha_Pago": "14/12/2026", "UUID": "550e8400-e29b-41d4-a716-446655440000"}
    values = rec._invoice_row_evidence(row)
    assert (values["line_amount"], values["unit_price"], values["stated_total"]) == (432, 480, 5002)
    assert rec._invoice_row_evidence({"Importe_Total": "432.00"})["line_amount"] == 432
    assert rec._invoice_row_evidence({"Total_Factura": "5,002.00"})["line_amount"] is None


@pytest.mark.parametrize(("text", "expected"), [
    ("1.234,56", 1234.56), ("1,234.56", 1234.56), ("S/ 2,500.00", 2500.0), ("2,500", 2500.0), ("10,5", 10.5),
    ("S/.169.00", 169.0), ("(150.00)", -150.0), ("-80", -80.0), ("$2,500.00 mxn", 2500.0), (99.9, 99.9),
    ("NO_ENCONTRADO", None), ("16%", None), ("", None),
])
def test_parse_amount(text, expected):
    """Peruvian/Latin and US number formats, currency symbols and missing values."""
    assert rec.parse_amount(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("15/10/2023", date(2023, 10, 15)), ("2023-10-15", date(2023, 10, 15)), ("15-10-2023", date(2023, 10, 15)),
    ("2023-10-15T10:00:00", date(2023, 10, 15)), ("NO_ENCONTRADO", None), ("mañana", None),
])
def test_parse_date(text, expected):
    """Day-first dates, ISO timestamps and missing values."""
    assert rec.parse_date(text) == expected


def invoice_rows(number="F001-123", lines=(("100.00",), ("50.00",)), tax="27.00", issuer="Servicios Andinos SAC", issued="01/10/2026"):
    """Invoice_Standard rows as Ignite API returns them (fields repeated per line)."""
    return [{"Numero_Factura": number, "Fecha_Factura": issued, "Emisor": issuer, "Receptor": "Ignite SAC", "IVA": tax,
             "Moneda": "PEN", "Importe_Total": amount[0]} for amount in lines]


def test_invoice_total_candidates_include_tax(reconciliation_sql):
    """Line totals are summed and the stated tax amount gives a second candidate total."""
    invoice = rec.invoice_from_rows(invoice_rows(), "f.pdf")
    assert invoice.number == "F001-123" and invoice.amounts == [150.0, 177.0] and invoice.total == 177.0


@pytest.mark.parametrize("tax", ["10.25%", "2982.75"])
def test_stated_invoice_total_excludes_subtotal_from_payment_candidates(tax, reconciliation_sql):
    """Use the stated payable total for SV-2026-403 with either representation of tax."""
    rows = invoice_rows(number="SV-2026-403", lines=(("20400",), ("8700",), ("6000",), ("3600",)), tax=tax)
    for row in rows:
        row.update(Subtotal="38700.00", Total_Factura="41682.75")

    invoice = rec.invoice_from_rows(rows, "invoice.pdf")

    assert invoice.amounts == [41682.75]
    assert invoice.total == 41682.75
    assert not invoice.missing_required_fields
    subtotal_payment = rec.Payment(38700.0, date(2026, 10, 2), "SV-2026-403", "SV-2026-403", "egreso", "subtotal.csv", currency="PEN")
    total_payment = rec.Payment(41682.75, date(2026, 10, 2), "SV-2026-403", "SV-2026-403", "egreso", "payment.csv", currency="PEN")
    result = rec.reconcile([invoice], [subtotal_payment, total_payment], today=date(2026, 10, 2))
    assert [match["payment"] for match in result["matched"]] == [total_payment]


def test_conflicting_stated_invoice_totals_are_incomplete(reconciliation_sql):
    """Conflicting total values cannot qualify the extracted invoice for an automatic match."""
    rows = invoice_rows()
    rows[0]["Total_Factura"] = "150.00"
    rows[1]["Total_Factura"] = "177.00"

    invoice = rec.invoice_from_rows(rows, "invoice.pdf")

    assert invoice.missing_required_fields


def test_invoice_template_aliases_and_additional_fields(deploy_rules, monkeypatch):
    """Resolve renamed template properties through configuration and ignore unrelated fields."""
    configured = rec.DBT_RULES["invoice_extraction_fields"]
    monkeypatch.setitem(rec.DBT_RULES, "invoice_extraction_fields", {
        **configured,
        "header": {**configured["header"], "number": ["InvoiceNo"]},
        "amounts": {**configured["amounts"], "stated_total": ["PayableAmount"]},
    })

    deploy_rules(rec.DBT_RULES)
    invoice = rec.invoice_from_rows([{"InvoiceNo": "SV-2026-403", "PayableAmount": "41682.75", "Extra": "99"}], "invoice.pdf")

    assert invoice.number == "SV-2026-403"
    assert invoice.amounts == [41682.75]


def test_statement_spreadsheet_and_receipt_payments():
    """Bank lines, spreadsheet rows (header found below a title) and receipts become payments."""
    statement = rec.payments_from_statement([
        {"Fecha_Movimiento": "05/10/2026", "Descripcion_Transaccion": "TRANSF SERVICIOS ANDINOS F001-123", "Retiro": "177.00", "Deposito": "NO_ENCONTRADO"},
        {"Fecha_Movimiento": "06/10/2026", "Descripcion_Transaccion": "Comisión", "Retiro": "NO_ENCONTRADO", "Deposito": "NO_ENCONTRADO"},
    ], "eecc.pdf")
    assert len(statement) == 1 and statement[0].amount == 177.0 and statement[0].direction == "egreso"
    sheet = [["Movimientos octubre"], ["Fecha", "Descripción", "Monto", "Referencia"], ["07/10/2026", "Pago cliente", "1.500,00", "OP-9"]]
    table = rec.payments_from_table(sheet, "pagos.xlsx")
    assert table[0].amount == 1500.0 and table[0].reference == "OP-9"
    receipt = rec.payments_from_receipt([{"Monto_Total": "$ 80.00", "fecha_pago": "08/10/2026", "Concepto": "Pago F002-7", "Referencia_Pago": "R1"}], "voucher.jpg")
    assert receipt[0].amount == 80.0 and "F002-7" in receipt[0].text


def test_table_without_amount_column_is_an_error():
    """A spreadsheet without date and amount columns is rejected with a clear message."""
    with pytest.raises(ValueError):
        rec.payments_from_table([["Nombre", "Edad"], ["Ana", 30]], "x.xlsx")


def test_reconcile_one_to_one_with_review_and_pending(reconciliation_sql):
    """Exact pay → matched (high), reference-only → review, unpaid → pending, unknown movement → unidentified."""
    paid = rec.invoice_from_rows(invoice_rows(), "f1.pdf")
    partial = rec.invoice_from_rows(invoice_rows(number="F001-200", lines=(("500.00",),), tax="", issued="02/10/2026"), "f2.pdf")
    unpaid = rec.invoice_from_rows(invoice_rows(number="F001-300", lines=(("999.00",),), tax="", issued="03/10/2026"), "f3.pdf")
    payments = [
        rec.Payment(177.0, date(2026, 10, 5), "TRANSF SERVICIOS ANDINOS F001-123", "", "egreso", "eecc", currency="PEN"),
        rec.Payment(250.0, date(2026, 10, 9), "abono parcial F001-200", "", "egreso", "eecc", currency="PEN"),
        rec.Payment(42.0, date(2026, 10, 9), "yape amigo", "", "egreso", "eecc", currency="PEN"),
    ]
    result = rec.reconcile([paid, partial, unpaid], payments)
    assert [m["invoice"].number for m in result["matched"]] == ["F001-123"] and result["matched"][0]["confidence"] == "high"
    assert [m["invoice"].number for m in result["review"]] == ["F001-200"]
    assert result["review"][0]["needs_attention"]
    assert [i.number for i in result["pending"]] == ["F001-300"]
    assert [p.amount for p in result["unidentified"]] == [42.0]


def test_payment_far_outside_window_is_not_matched_on_amount_alone(reconciliation_sql):
    """Same amount but a payment a year later loses the date points and is not auto-matched."""
    invoice = rec.invoice_from_rows(invoice_rows(number="X", lines=(("300.00",),), tax="", issuer="Otro"), "f.pdf")
    late = rec.Payment(300.0, date(2027, 12, 1), "pago", "", "egreso", "eecc")
    assert rec.reconcile([invoice], [late])["matched"] == []
