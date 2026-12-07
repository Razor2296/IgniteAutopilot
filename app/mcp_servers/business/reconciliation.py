"""Payment reconciliation: invoices (Ignite API Invoice_Standard rows) against payments.

Payments come from bank statements (Bank_Statement rows), payment receipts (Payment_Receipt)
or spreadsheets (xlsx/csv with date / amount / description / reference columns). Each
invoice/payment pair is scored on amount, invoice number in the payment text, counterparty
names and dates; pairs are assigned one-to-one from the best score down.
"""

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from backend.core.module_config import module_value

logger = logging.getLogger("autopilot.mcp.documents.reconciliation")

SCORE_AMOUNT = module_value("reconciliation", "score_amount")
"""Points when the payment amount matches one of the invoice totals."""

SCORE_REFERENCE = module_value("reconciliation", "score_reference")
"""Points when the invoice number appears in the payment description/reference."""

SCORE_PARTY = module_value("reconciliation", "score_party")
"""Points when a counterparty name appears in the payment text."""

SCORE_DATE = module_value("reconciliation", "score_date")
"""Points when the payment date falls in the invoice's payment window."""

PENALTY_DATE = module_value("reconciliation", "penalty_date")
"""Points removed when both dates are known and the payment is outside the window."""

MATCH_THRESHOLD = module_value("reconciliation", "match_threshold")
"""Minimum score to call a pair reconciled."""

REVIEW_THRESHOLD = module_value("reconciliation", "review_threshold")
"""Pairs between this and MATCH_THRESHOLD are proposed for manual review."""

HIGH_CONFIDENCE = module_value("reconciliation", "high_confidence")
"""Score from which a match is reported as high confidence."""

NO_CHARGE_TOTAL = 0.005
"""Invoices with a stated total below this have nothing to pay (usage invoices that round to 0.00)."""

DATE_FORMATS = tuple(module_value("reconciliation", "date_formats"))
"""Accepted date formats, tried in order (day-first, as in Ignite API templates)."""

EMPTY_VALUES = frozenset(module_value("reconciliation", "empty_values"))
"""Values Ignite API (or people) use for a missing field."""

INVOICE_LINE_MANDATORY_TEXT_FIELDS = tuple(module_value("reconciliation", "invoice_line_mandatory_text_fields"))
"""Invoice_Standard text fields that are mandatory on each product/service row."""

INVOICE_LINE_MANDATORY_AMOUNT_FIELDS = tuple(module_value("reconciliation", "invoice_line_mandatory_amount_fields"))
"""Invoice_Standard numeric fields that are mandatory on each product/service row."""

INVOICE_LINE_IDENTITY_AMOUNT_FIELDS = tuple(module_value("reconciliation", "invoice_line_identity_amount_fields"))
"""Amount fields that mark a row as a real line item (header carriers may set Cantidad=1)."""

SPREADSHEET_COLUMNS = module_value("reconciliation", "spreadsheet_columns")
"""Header keywords used to find each column in a payments spreadsheet."""

DIRECTION_VALUES = module_value("reconciliation", "direction_values")
"""Values of a direction column; anything else falls back to the sign of the amount."""

CURRENCY_ALIASES = module_value("reconciliation", "currency_aliases")
"""Recognized currency names that can be normalized without inferring from the invoice."""

REASON_AMOUNT = "amount"
"""Reason: the payment amount equals an invoice total."""

REASON_NUMBER = "invoice number"
"""Reason: the invoice number appears in the payment text (or both invoices share it)."""

REASON_TAX_ID = "tax ID"
"""Reason: same supplier tax ID (RUC) on the extracted and the registered invoice."""

REASON_PARTY = "counterparty"
"""Reason: the supplier's name appears in the payment text."""

REASON_DATE = "date"
"""Reason: the payment date falls in the invoice's payment window."""

REASON_LATE = "date outside the window"
"""Reason: the payment date falls outside the invoice's payment window (penalized)."""

FUTURE_PAYMENT_REASON = "future payment date"
"""Reason added to a pair whose payment is dated after today; such pairs go to review, never matched."""

MISSING_REQUIRED_FIELDS = "missing required fields"
"""Reason a candidate with incomplete invoice or payment data needs review."""

INVOICE_COLUMNS = module_value("reconciliation", "invoice_columns")
"""Header keywords used to find each column in an invoices table (an ERP view or spreadsheet)."""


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
    if isinstance(value, (int, float, Decimal)):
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
    document_sha: str = ""
    missing_required_fields: bool = False

    @property
    def total(self) -> float:
        """The largest candidate total (with tax when the invoice states it)."""
        return max(self.amounts) if self.amounts else 0.0

    @property
    def no_charge(self) -> bool:
        """True when the invoice states a total and it is zero (nothing to collect)."""
        return bool(self.amounts) and self.total < NO_CHARGE_TOTAL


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
    document_sha: str = ""
    currency: str = ""


def is_invoice_line_item(row: dict[str, Any]) -> bool:
    """True for product/service rows; false for header/summary carriers without line identity fields."""
    return any(clean(row.get(field)) for field in INVOICE_LINE_MANDATORY_TEXT_FIELDS) or any(
        parse_amount(row.get(field)) is not None for field in INVOICE_LINE_IDENTITY_AMOUNT_FIELDS
    )


def line_item_fields_complete(row: dict[str, Any]) -> bool:
    """True when every Invoice_Standard mandatory field on the row is present (NO_ENCONTRADO only hurts those)."""
    return all(clean(row.get(field)) for field in INVOICE_LINE_MANDATORY_TEXT_FIELDS) and all(
        parse_amount(row.get(field)) is not None for field in INVOICE_LINE_MANDATORY_AMOUNT_FIELDS
    )


def invoice_from_rows(rows: list[dict[str, Any]], source: str, *, require_line_items: bool = False) -> Invoice | None:
    """Aggregate Invoice_Standard rows into one invoice (line totals summed; + tax amount when given)."""
    if not rows:
        return None

    def first(name: str) -> str:
        """First non-empty value of a field across rows."""
        return next((clean(row.get(name)) for row in rows if clean(row.get(name))), "")

    item_rows = [row for row in rows if is_invoice_line_item(row)]
    line_amounts = [a for a in (parse_amount(row.get("Importe_Total")) for row in item_rows) if a is not None]
    line_total = sum(line_amounts)
    subtotal = parse_amount(first("Subtotal"))
    tax = parse_amount(first("IVA"))
    candidates = {round(value, 2) for value in (line_total, subtotal) if value}
    total_includes_tax = bool(line_total and subtotal and tax and abs(line_total - (subtotal + tax)) <= 0.01)
    for base in list(candidates):
        if tax and tax < base and not (total_includes_tax and base == round(line_total, 2)):
            candidates.add(round(base + tax, 2))
    if not candidates and (line_amounts or subtotal is not None):
        candidates = {0.0}
    missing_details = require_line_items and (not item_rows or any(not line_item_fields_complete(row) for row in item_rows))
    return Invoice(
        number=first("Numero_Factura"), issued=parse_date(first("Fecha_Factura")), issuer=first("Emisor"),
        receiver=first("Receptor"), tax_id=first("RFC_Emisor"), currency=first("Moneda"),
        amounts=sorted(candidates), source=source, lines=len(item_rows), missing_required_fields=missing_details,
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
            currency=clean(row.get("Moneda")),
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
            amount=abs(amount), paid=parse_date(row.get("fecha_pago")) or parse_date(row.get("Fecha_Pago"))
            or parse_date(row.get("Fecha_Transaccion")),
            text=" ".join(clean(row.get(k)) for k in ("Concepto", "Pagador", "Beneficiario", "Metodo_Pago")),
            reference=clean(row.get("Referencia_Pago")), direction="comprobante", source=source,
            extra={"estado": clean(row.get("Estado_Transaccion"))}, currency=clean(row.get("Moneda")),
        ))
    return payments


def find_columns(header: list[Any], spec: dict[str, tuple[str, ...]] | None = None) -> dict[str, int]:
    """Map roles (date/amount/description/reference by default) to column indexes from a table header."""
    folded = [fold(str(cell or "")).strip() for cell in header]
    columns: dict[str, int] = {}
    for role, keywords in (spec or SPREADSHEET_COLUMNS).items():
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
        raise ValueError(f"No date and amount columns found in {source}.")
    header = list(rows[start])
    columns = find_columns(header)
    payments = []
    for row in rows[start + 1:]:
        row = list(row) + [None] * (len(header) - len(row))
        amount = parse_amount(row[columns["amount"]])
        if not amount:
            continue
        stated = direction_of(row[columns["direction"]]) if "direction" in columns else ""
        payments.append(Payment(
            amount=abs(amount), paid=parse_date(row[columns["date"]]),
            text=clean(row[columns["description"]]) if "description" in columns else "",
            reference=clean(row[columns["reference"]]) if "reference" in columns else "",
            direction=stated or ("ingreso" if amount > 0 else "egreso"), source=source,
            currency=clean(row[columns["currency"]]) if "currency" in columns else "",
        ))
    return payments


def direction_of(value: Any) -> str:
    """'ingreso' / 'egreso' from a direction cell ('' when the value is not recognized)."""
    word = fold(clean(value)).strip()
    return next((direction for direction, words in DIRECTION_VALUES.items() if word in words), "")


def currency_code(value: str) -> str:
    """Normalize an explicit currency code or a recognized source label."""
    raw = clean(value)
    name = fold(raw).strip()
    if name in CURRENCY_ALIASES:
        return CURRENCY_ALIASES[name]
    if re.fullmatch(r"[a-z]{3}", name):
        return name.upper()
    explicit = re.search(r"\(([A-Za-z]{3})\)$", raw)
    return explicit[1].upper() if explicit else ""


def is_bank_charge(payment: Payment, keywords: list[str] | tuple[str, ...]) -> bool:
    """True when a movement contains one of the configured bank-charge words (AUTOPILOT_BANK_CHARGE_KEYWORDS)."""
    text = f" {fold(f'{payment.text} {payment.reference}')}"
    return any(f" {fold(keyword).strip()}" in text for keyword in keywords if keyword.strip())


def invoices_from_table(rows: list[list[Any]], source: str) -> list[Invoice]:
    """Turn an invoices table (first row with a number and a total column = header) into invoices, one per row.

    Raises:
        ValueError: no header with an invoice number and a total was found.
    """
    start = next((index for index, row in enumerate(rows[:15]) if {"number", "total"} <= set(find_columns(list(row), INVOICE_COLUMNS))), None)
    if start is None:
        raise ValueError(f"No invoice number and total columns found in {source}.")
    header = list(rows[start])
    columns = find_columns(header, INVOICE_COLUMNS)

    def cell(row: list[Any], role: str) -> str:
        """Cleaned value of a role's column ('' when the table has no such column)."""
        return clean(row[columns[role]]) if role in columns else ""

    invoices = []
    for row in rows[start + 1:]:
        row = list(row) + [None] * (len(header) - len(row))
        total = parse_amount(row[columns["total"]])
        number = cell(row, "number")
        if not (number and total):
            continue
        invoices.append(Invoice(
            number=number, issued=parse_date(row[columns["date"]]) if "date" in columns else None, issuer=cell(row, "issuer"),
            receiver="", tax_id=cell(row, "tax_id"), currency=cell(row, "currency"), amounts=[round(abs(total), 2)],
            source=f"{source} · {number}", lines=1,
        ))
    return invoices


def validate_invoices(extracted: list[Invoice], registered: list[Invoice], tolerance: float = 0.01) -> tuple[list[dict[str, Any]], list[Invoice]]:
    """Cross extracted invoices with the ones registered in the user's system.

    Same number plus same total or same tax id = validated; same tax id and total with a misread number also
    validates. Returns (validated pairs with reasons, extracted invoices not found in the registry).
    """
    validated, missing, used = [], [], set()
    for invoice in extracted:
        best: tuple[int, int, list[str]] | None = None
        for index, known in enumerate(registered):
            if index in used:
                continue
            if invoice.currency and known.currency and currency_code(invoice.currency) != currency_code(known.currency):
                continue
            if invoice.tax_id and known.tax_id and compact(invoice.tax_id) != compact(known.tax_id):
                continue
            reasons = []
            if len(compact(invoice.number)) >= 3 and compact(invoice.number) == compact(known.number):
                reasons.append(REASON_NUMBER)
            if any(abs(a - b) <= tolerance for a in invoice.amounts for b in known.amounts):
                reasons.append(REASON_AMOUNT)
            if invoice.tax_id and compact(invoice.tax_id) == compact(known.tax_id):
                reasons.append(REASON_TAX_ID)
            strong = REASON_NUMBER in reasons and len(reasons) >= 2 or {REASON_AMOUNT, REASON_TAX_ID} <= set(reasons)
            if strong and (best is None or len(reasons) > len(best[2])):
                best = (len(reasons), index, reasons)
        if best is None:
            missing.append(invoice)
            continue
        used.add(best[1])
        validated.append({"extracted": invoice, "registered": registered[best[1]], "reasons": best[2]})
    return validated, missing


def dedupe_payments(payments: list[Payment]) -> list[Payment]:
    """Drop repeated evidence of a payment with a reference, amount and date; first wins."""
    seen: set[str] = set()
    unique = []
    for payment in payments:
        key = payment_identity(payment)
        if key and key in seen:
            continue
        seen.add(key)
        unique.append(payment)
    return unique


def invoice_identity(invoice: Invoice) -> str:
    """Identify a consistent copy of an invoice issued by a known taxpayer."""
    tax_id = compact(invoice.tax_id)
    number = clean(invoice.number).casefold()
    currency = compact(invoice.currency)
    if not (tax_id and number and currency and invoice.amounts):
        return _fingerprint("invoice_file", invoice.document_sha) if invoice.document_sha else ""
    return _fingerprint(tax_id, number, currency, f"{invoice.total:.2f}")


def payment_identity(payment: Payment) -> str:
    """Identify a payment with a usable operation reference and booking date."""
    reference = compact(payment.reference)
    if len(reference) < 3 or not payment.paid:
        return _fingerprint("payment_file", payment.document_sha) if payment.document_sha else ""
    return _fingerprint(reference, payment.paid.isoformat(), f"{payment.amount:.2f}")


def _fingerprint(*fields: str) -> str:
    """Encode matching evidence as a fixed-width value for settlement history."""
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


def dedupe_invoices(invoices: list[Invoice]) -> list[Invoice]:
    """Retain the first copy of each consistent invoice, preserving uncertain ones."""
    seen: set[str] = set()
    unique = []
    for invoice in invoices:
        key = invoice_identity(invoice)
        if key and key in seen:
            continue
        seen.add(key)
        unique.append(invoice)
    return unique


def score(invoice: Invoice, payment: Payment, tolerance: float, days_window: int) -> tuple[int, list[str]]:
    """Score how likely `payment` pays `invoice`; returns (score, reasons)."""
    points, reasons = 0, []
    if any(abs(amount - payment.amount) <= max(tolerance, amount * 0.001) for amount in invoice.amounts):
        points += SCORE_AMOUNT
        reasons.append(REASON_AMOUNT)
    haystack = compact(f"{payment.text} {payment.reference}")
    number = compact(invoice.number)
    if len(number) >= 3 and number in haystack:
        points += SCORE_REFERENCE
        reasons.append(REASON_NUMBER)
    party_words = {w for w in fold(f"{invoice.issuer} {invoice.receiver}").split() if len(w) >= 4}
    if party_words and party_words & set(fold(payment.text).split()):
        points += SCORE_PARTY
        reasons.append(REASON_PARTY)
    if invoice.issued and payment.paid:
        if invoice.issued - timedelta(days=5) <= payment.paid <= invoice.issued + timedelta(days=days_window):
            points += SCORE_DATE
            reasons.append(REASON_DATE)
        else:
            points -= PENALTY_DATE
            reasons.append(REASON_LATE)
    return points, reasons


def invoice_fields_complete(invoice: Invoice) -> bool:
    """Return whether mandatory line fields are complete and the invoice has at least one amount to match."""
    return not invoice.missing_required_fields and bool(invoice.amounts)


def reconcile(invoices: list[Invoice], payments: list[Payment], tolerance: float = 0.01, days_window: int = 60,
              today: date | None = None, allow_future: bool = False,
              bank_charge_words: list[str] | tuple[str, ...] = ()) -> dict[str, list[dict[str, Any]]]:
    """Match invoices and payments one-to-one; return matched, review, pending invoices, unidentified payments,
    bank_charges (unmatched movements with one of `bank_charge_words`) and no_charge invoices (total 0.00: listed,
    never pending nor matched).

    A payment dated after `today` is never matched automatically (its pair goes to review) unless `allow_future`.
    """
    today = today or date.today()
    no_charge = [invoice for invoice in invoices if invoice.no_charge and invoice_fields_complete(invoice)]
    invoices = [invoice for invoice in invoices if invoice not in no_charge]
    pairs = []
    invoice_candidates: dict[int, list[int]] = {}
    payment_candidates: dict[int, list[int]] = {}
    for i, invoice in enumerate(invoices):
        if not invoice.amounts:
            continue
        for p, payment in enumerate(payments):
            invoice_currency, payment_currency = currency_code(invoice.currency), currency_code(payment.currency)
            if payment.direction == "ingreso" or (invoice_currency and payment_currency and invoice_currency != payment_currency):
                continue
            points, reasons = score(invoice, payment, tolerance, days_window)
            if not allow_future and payment.paid and payment.paid > today:
                reasons = [*reasons, FUTURE_PAYMENT_REASON]
            if not invoice_fields_complete(invoice) or not payment.paid or not payment_currency or payment.direction not in ("egreso", "comprobante"):
                reasons.append(MISSING_REQUIRED_FIELDS)
            if points >= REVIEW_THRESHOLD:
                exact_amount = any(round(amount, 2) == round(payment.amount, 2) for amount in invoice.amounts)
                confirmable = (points >= MATCH_THRESHOLD and exact_amount and REASON_AMOUNT in reasons
                               and (REASON_NUMBER in reasons or REASON_PARTY in reasons)
                               and FUTURE_PAYMENT_REASON not in reasons and MISSING_REQUIRED_FIELDS not in reasons)
                pairs.append((confirmable, points, i, p, reasons))
                if confirmable:
                    invoice_candidates.setdefault(i, []).append(points)
                    payment_candidates.setdefault(p, []).append(points)
    for index, (confirmable, points, i, p, reasons) in enumerate(pairs):
        if confirmable and (max(invoice_candidates[i]) != points or invoice_candidates[i].count(points) != 1
                            or max(payment_candidates[p]) != points or payment_candidates[p].count(points) != 1):
            pairs[index] = (False, points, i, p, [*reasons, "ambiguous payment candidates"])
    pairs.sort(key=lambda item: (item[0], item[1]), reverse=True)
    used_invoices, used_payments = set(), set()
    matched, review = [], []
    for confirmable, points, i, p, reasons in pairs:
        if i in used_invoices or p in used_payments:
            continue
        used_invoices.add(i)
        used_payments.add(p)
        entry = {"invoice": invoices[i], "payment": payments[p], "score": points, "reasons": reasons}
        if confirmable:
            entry["confidence"] = "high" if points >= HIGH_CONFIDENCE else "medium"
            matched.append(entry)
        else:
            review.append(entry)
    unmatched_invoices = [inv for i, inv in enumerate(invoices) if i not in used_invoices]
    unmatched_payments = [pay for p, pay in enumerate(payments) if p not in used_payments]
    pending = [inv for inv in unmatched_invoices if invoice_fields_complete(inv)]
    leftover = [pay for pay in unmatched_payments if pay.direction == "ingreso" or (pay.paid and currency_code(pay.currency))]
    incomplete = [{"invoice": inv} for inv in unmatched_invoices if not invoice_fields_complete(inv)] + [
        {"payment": pay} for pay in unmatched_payments if pay.direction != "ingreso" and (not pay.paid or not currency_code(pay.currency))
    ]
    bank_charges = [pay for pay in leftover if is_bank_charge(pay, bank_charge_words)]
    unidentified = [pay for pay in leftover if not is_bank_charge(pay, bank_charge_words)]
    logger.info("Reconciliation: %d matched, %d review, %d pending, %d unidentified, %d bank charges, %d no charge",
                len(matched), len(review), len(pending), len(unidentified), len(bank_charges), len(no_charge))
    return {"matched": matched, "review": review, "pending": pending, "unidentified": unidentified,
            "bank_charges": bank_charges, "no_charge": no_charge, "incomplete": incomplete}
