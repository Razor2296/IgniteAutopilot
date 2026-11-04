"""Payment reconciliation: invoices (Ignite API Invoice_Standard rows) against payments.

Payments come from bank statements (Bank_Statement rows), payment receipts (Payment_Receipt)
or spreadsheets (xlsx/csv with date / amount / description / reference columns). Each
invoice/payment pair is scored on amount, invoice number in the payment text, counterparty
names and dates; pairs are assigned one-to-one from the best score down.
"""

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

logger = logging.getLogger("autopilot.mcp.documents.reconciliation")

SCORE_AMOUNT = 50
"""Points when the payment amount matches one of the invoice totals."""

SCORE_REFERENCE = 35
"""Points when the invoice number appears in the payment description/reference."""

SCORE_PARTY = 10
"""Points when a counterparty name appears in the payment text."""

SCORE_DATE = 5
"""Points when the payment date falls in the invoice's payment window."""

PENALTY_DATE = 20
"""Points removed when both dates are known and the payment is outside the window."""

MATCH_THRESHOLD = 50
"""Minimum score to call a pair reconciled."""

REVIEW_THRESHOLD = 35
"""Pairs between this and MATCH_THRESHOLD are proposed for manual review."""

HIGH_CONFIDENCE = 85
"""Score from which a match is reported as high confidence."""

DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y", "%d.%m.%Y", "%Y/%m/%d", "%m/%d/%Y")
"""Accepted date formats, tried in order (day-first, as in Ignite API templates)."""

EMPTY_VALUES = {"", "no_encontrado", "no encontrado", "n/a", "na", "null", "none", "-"}
"""Values Ignite API (or people) use for a missing field."""

SPREADSHEET_COLUMNS = {
    "date": ("fecha", "date", "f. operacion", "fecha operacion", "fecha valor"),
    "amount": ("monto", "importe", "amount", "valor", "total", "abono", "deposito", "depósito", "cargo", "retiro", "credito", "débito", "debito", "crédito"),
    "description": ("descripcion", "descripción", "concepto", "detalle", "glosa", "description", "movimiento"),
    "reference": ("referencia", "ref", "operacion", "operación", "numero", "número", "nro", "documento", "folio"),
}
"""Header keywords used to find each column in a payments spreadsheet."""


def clean(value: Any) -> str:
    """Return the text of a field, '' for Ignite API's NO_ENCONTRADO and similar."""
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in EMPTY_VALUES else text


def fold(text: str) -> str:
    """Lowercase, strip accents and keep letters/digits/spaces (for fuzzy text matching)."""
    normalized = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9 ]+", " ", normalized)


def compact(text: str) -> str:
    """Letters and digits only, lowercase (to find invoice numbers inside free text)."""
    return re.sub(r"[^a-z0-9]", "", fold(text))


def parse_amount(value: Any) -> float | None:
    """Parse '1.234,56', '1,234.56', 'S/ 2,500.00', '(150.00)' or numbers; None when not a number."""
    if isinstance(value, (int, float)):
        return float(value)
    text = clean(value)
    if not text or "%" in text:
        return None
    negative = text.startswith("(") and text.endswith(")") or text.lstrip().startswith("-")
    digits = re.sub(r"[^0-9,\.]", "", text)
    if not re.search(r"\d", digits):
        return None
    if "," in digits and "." in digits:
        decimal = "," if digits.rfind(",") > digits.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        digits = digits.replace(thousands, "").replace(decimal, ".")
    elif "," in digits:
        head, _, tail = digits.rpartition(",")
        digits = digits.replace(",", "") if len(tail) == 3 and head.replace(",", "").isdigit() else head.replace(",", "") + "." + tail
    elif digits.count(".") > 1:
        head, _, tail = digits.rpartition(".")
        digits = head.replace(".", "") + "." + tail
    try:
        amount = float(digits)
    except ValueError:
        logger.debug("Not an amount: %r", text)
        return None
    return -amount if negative else amount


def parse_date(value: Any) -> date | None:
    """Parse a date in the usual day-first formats (also datetime objects)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean(value)
    if not text:
        return None
    text = text.split("T")[0].split(" ")[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            logger.debug("Date %r does not match %s", text, fmt)
            continue
    return None


@dataclass
class Invoice:
    """One invoice aggregated from its extracted rows."""

    number: str
    issued: date | None
    issuer: str
    receiver: str
    tax_id: str
    currency: str
    amounts: list[float]
    source: str
    lines: int = 0

    @property
    def total(self) -> float:
        """The largest candidate total (with tax when the invoice states it)."""
        return max(self.amounts) if self.amounts else 0.0


@dataclass
class Payment:
    """One payment movement (bank line, receipt or spreadsheet row)."""

    amount: float
    paid: date | None
    text: str
    reference: str
    direction: str
    source: str
    extra: dict[str, str] = field(default_factory=dict)


def invoice_from_rows(rows: list[dict[str, Any]], source: str) -> Invoice | None:
    """Aggregate Invoice_Standard rows into one invoice (line totals summed; + tax amount when given)."""
    if not rows:
        return None

    def first(name: str) -> str:
        """First non-empty value of a field across rows."""
        return next((clean(row.get(name)) for row in rows if clean(row.get(name))), "")

    line_total = sum(a for a in (parse_amount(row.get("Importe_Total")) for row in rows) if a is not None)
    subtotal = parse_amount(first("Subtotal"))
    tax = parse_amount(first("IVA"))
    candidates = {round(value, 2) for value in (line_total, subtotal) if value}
    for base in list(candidates):
        if tax and tax < base:
            candidates.add(round(base + tax, 2))
    return Invoice(
        number=first("Numero_Factura"), issued=parse_date(first("Fecha_Factura")), issuer=first("Emisor"),
        receiver=first("Receptor"), tax_id=first("RFC_Emisor"), currency=first("Moneda"),
        amounts=sorted(candidates), source=source, lines=len(rows),
    )


def payments_from_statement(rows: list[dict[str, Any]], source: str) -> list[Payment]:
    """Turn Bank_Statement rows into payments (deposits = ingreso, withdrawals = egreso)."""
    payments = []
    for row in rows:
        deposit, withdrawal = parse_amount(row.get("Deposito")), parse_amount(row.get("Retiro"))
        amount, direction = (deposit, "ingreso") if deposit else (withdrawal, "egreso")
        if not amount:
            continue
        payments.append(Payment(
            amount=abs(amount), paid=parse_date(row.get("Fecha_Movimiento")),
            text=" ".join(clean(row.get(k)) for k in ("Descripcion_Transaccion", "Tipo_Movimiento", "Clasificacion")),
            reference=clean(row.get("Referencia_Movimiento")), direction=direction, source=source,
        ))
    return payments


def payments_from_receipt(rows: list[dict[str, Any]], source: str) -> list[Payment]:
    """Turn Payment_Receipt fields into one payment per row."""
    payments = []
    for row in rows:
        amount = parse_amount(row.get("Monto_Total"))
        if not amount:
            continue
        payments.append(Payment(
            amount=abs(amount), paid=parse_date(row.get("fecha_pago")) or parse_date(row.get("Fecha_Transaccion")),
            text=" ".join(clean(row.get(k)) for k in ("Concepto", "Pagador", "Beneficiario", "Metodo_Pago")),
            reference=clean(row.get("Referencia_Pago")), direction="comprobante", source=source,
            extra={"estado": clean(row.get("Estado_Transaccion"))},
        ))
    return payments


def find_columns(header: list[Any]) -> dict[str, int]:
    """Map date/amount/description/reference to column indexes from a spreadsheet header."""
    folded = [fold(str(cell or "")).strip() for cell in header]
    columns: dict[str, int] = {}
    for role, keywords in SPREADSHEET_COLUMNS.items():
        for index, name in enumerate(folded):
            if index in columns.values():
                continue
            if any(name == fold(k).strip() or name.startswith(fold(k).strip()) for k in keywords):
                columns[role] = index
                break
    return columns


def payments_from_table(rows: list[list[Any]], source: str) -> list[Payment]:
    """Turn spreadsheet rows (first row with a date and amount column = header) into payments."""
    start = next((index for index, row in enumerate(rows[:15]) if {"amount", "date"} <= set(find_columns(list(row)))), None)
    if start is None:
        raise ValueError(f"No encontré columnas de fecha y monto en {source}.")
    header = list(rows[start])
    columns = find_columns(header)
    payments = []
    for row in rows[start + 1:]:
        row = list(row) + [None] * (len(header) - len(row))
        amount = parse_amount(row[columns["amount"]])
        if not amount:
            continue
        payments.append(Payment(
            amount=abs(amount), paid=parse_date(row[columns["date"]]),
            text=clean(row[columns["description"]]) if "description" in columns else "",
            reference=clean(row[columns["reference"]]) if "reference" in columns else "",
            direction="ingreso" if amount > 0 else "egreso", source=source,
        ))
    return payments


def score(invoice: Invoice, payment: Payment, tolerance: float, days_window: int) -> tuple[int, list[str]]:
    """Score how likely `payment` pays `invoice`; returns (score, reasons)."""
    points, reasons = 0, []
    if any(abs(amount - payment.amount) <= max(tolerance, amount * 0.001) for amount in invoice.amounts):
        points += SCORE_AMOUNT
        reasons.append("monto")
    haystack = compact(f"{payment.text} {payment.reference}")
    number = compact(invoice.number)
    if len(number) >= 3 and number in haystack:
        points += SCORE_REFERENCE
        reasons.append("n° de factura")
    party_words = {w for w in fold(f"{invoice.issuer} {invoice.receiver}").split() if len(w) >= 4}
    if party_words and party_words & set(fold(payment.text).split()):
        points += SCORE_PARTY
        reasons.append("contraparte")
    if invoice.issued and payment.paid:
        if invoice.issued - timedelta(days=5) <= payment.paid <= invoice.issued + timedelta(days=days_window):
            points += SCORE_DATE
            reasons.append("fecha")
        else:
            points -= PENALTY_DATE
            reasons.append("fecha fuera de plazo")
    return points, reasons


def reconcile(invoices: list[Invoice], payments: list[Payment], tolerance: float = 0.01, days_window: int = 60) -> dict[str, list[dict[str, Any]]]:
    """Match invoices and payments one-to-one; return matched, review, pending invoices and unidentified payments."""
    pairs = []
    for i, invoice in enumerate(invoices):
        for p, payment in enumerate(payments):
            points, reasons = score(invoice, payment, tolerance, days_window)
            if points >= REVIEW_THRESHOLD:
                pairs.append((points, i, p, reasons))
    pairs.sort(key=lambda item: item[0], reverse=True)
    used_invoices, used_payments = set(), set()
    matched, review = [], []
    for points, i, p, reasons in pairs:
        if i in used_invoices or p in used_payments:
            continue
        used_invoices.add(i)
        used_payments.add(p)
        entry = {"invoice": invoices[i], "payment": payments[p], "score": points, "reasons": reasons}
        if points >= MATCH_THRESHOLD and "monto" in reasons:
            entry["confidence"] = "alta" if points >= HIGH_CONFIDENCE else "media"
            matched.append(entry)
        else:
            review.append(entry)
    pending = [inv for i, inv in enumerate(invoices) if i not in used_invoices]
    unidentified = [pay for p, pay in enumerate(payments) if p not in used_payments]
    logger.info("Reconciliation: %d matched, %d review, %d pending, %d unidentified", len(matched), len(review), len(pending), len(unidentified))
    return {"matched": matched, "review": review, "pending": pending, "unidentified": unidentified}
