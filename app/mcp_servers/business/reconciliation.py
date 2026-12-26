"""Normalize payment evidence and run the reconciliation model through dbt."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import unicodedata
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypeVar
from uuid import uuid4

import psycopg
import yaml
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from backend.core.module_config import module_value
from backend.core.paths import APP_DIR, DATA_FOLDER_NAME, LOCAL_APPDATA_ENV
from backend.core.settings import NO_WINDOW, database_url
from mcp_servers.business import flow_store

logger = logging.getLogger("autopilot.mcp.documents.reconciliation")

DBT_PROJECT = APP_DIR / "dbt_objects"
"""The bundled project that defines and runs document reconciliation."""

REQUEST_SCHEMA_SQL = (DBT_PROJECT / "sql" / "conciliacion_pagos" / "reconciliation_requests.sql").read_text(encoding="utf-8")
"""DDL for initializing or upgrading the short-lived reconciliation handoff."""

DBT_TIMEOUT_SECONDS = module_value("reconciliation", "dbt_timeout_seconds")
"""Maximum duration of one targeted dbt invocation."""

DBT_REQUEST_RETENTION_HOURS = module_value("reconciliation", "dbt_request_retention_hours")
"""Age at which an unattended reconciliation handoff may be purged."""

DBT_RULES = yaml.safe_load((DBT_PROJECT / "dbt_project.yml").read_text(encoding="utf-8"))["vars"]
"""Business configuration read by the report from the same project that calculates outcomes."""

_Record = TypeVar("_Record")


def dbt_score(key: str) -> int:
    """Read a score from the dbt project for display in the workbook."""
    return DBT_RULES["criterios_flujo"][key]


SCORE_AMOUNT = dbt_score("score_amount")
"""Points when the payment amount matches one of the invoice totals."""

SCORE_REFERENCE = dbt_score("score_reference")
"""Points when the invoice number appears in the payment description/reference."""

SCORE_PARTY = dbt_score("score_party")
"""Points when a counterparty name appears in the payment text."""

SCORE_DATE = dbt_score("score_date")
"""Points when the payment date falls in the invoice's payment window."""

PENALTY_DATE = dbt_score("penalty_date")
"""Points removed when both dates are known and the payment is outside the window."""

MATCH_THRESHOLD = dbt_score("match_threshold")
"""Minimum score to call a pair reconciled."""

REVIEW_THRESHOLD = dbt_score("review_threshold")
"""Pairs between this and MATCH_THRESHOLD are proposed for manual review."""

HIGH_CONFIDENCE = dbt_score("high_confidence")
"""Score from which a match is reported as high confidence."""

DATE_FORMATS = tuple(module_value("reconciliation", "date_formats"))
"""Accepted date formats, tried in order (day-first, as in Ignite API templates)."""

EMPTY_VALUES = frozenset(module_value("reconciliation", "empty_values"))
"""Values Ignite API (or people) use for a missing field."""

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


def invoice_from_rows(rows: list[dict[str, Any]], source: str, *, require_line_items: bool = False) -> Invoice | None:
    """Resolve one invoice with the dbt amount and line-quality rules."""
    return invoices_from_extractions([(rows, source, require_line_items)])[0]


def invoices_from_extractions(
    inputs: list[tuple[list[dict[str, Any]], str, bool]], *, conn: psycopg.Connection | None = None,
) -> list[Invoice | None]:
    """Parse template fields and resolve the amounts for all documents in one dbt request.

    Raises:
        RuntimeError: dbt failed to return invoice evidence.
        psycopg.Error: The reconciliation request could not be processed.
    """
    extractions = [
        {"idx": idx, "require_line_items": require_line_items, "rows": [_invoice_row_evidence(row) for row in rows]}
        for idx, (rows, _, require_line_items) in enumerate(inputs)
    ]
    resolved = _execute_dbt("invoice_amounts", {"extractions": extractions}, conn) if extractions else []
    evidence = {row["idx"]: row for row in resolved}
    if evidence.keys() != {extraction["idx"] for extraction in extractions}:
        raise RuntimeError("dbt did not return evidence for every invoice.")
    return [None if evidence[idx].get("unreadable") else _invoice_from_evidence(rows, source, evidence[idx])
            for idx, (rows, source, _) in enumerate(inputs)]


def _invoice_row_evidence(row: dict[str, Any]) -> dict[str, Any]:
    """Parse configured template aliases into the input field types dbt expects."""
    fields = DBT_RULES["invoice_extraction_fields"]
    return {
        **{
            role: next((value for alias in aliases if (value := parse_amount(row.get(alias))) is not None), None)
            for role, aliases in fields["amounts"].items()
        },
        **{
            role: any(clean(row.get(alias)) for alias in aliases)
            for role, aliases in fields["text_presence"].items()
        },
    }


def _invoice_from_evidence(rows: list[dict[str, Any]], source: str, evidence: dict[str, Any]) -> Invoice:
    """Hydrate a stable invoice contract from configured field aliases and dbt evidence."""
    header = {
        role: next((value for row in rows for alias in aliases if (value := clean(row.get(alias)))), "")
        for role, aliases in DBT_RULES["invoice_extraction_fields"]["header"].items()
    }
    issued = parse_date(header.pop("issued"))
    return Invoice(
        issued=issued, **header, amounts=evidence["amounts"], source=source, lines=evidence["lines"],
        missing_required_fields=evidence["missing_required_fields"],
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


def validate_invoices(extracted: list[Invoice], registered: list[Invoice], tolerance: float | None = None, *,
                      conn: psycopg.Connection | None = None) -> tuple[list[dict[str, Any]], list[Invoice]]:
    """Validate extracted invoices against the ERP through the dbt-installed rules.

    Raises:
        RuntimeError: Neon is not configured.
        psycopg.Error: The dbt rules could not be executed.
    """
    if not extracted:
        return [], []
    rows = _execute_dbt("validate", {
        "invoices": _registry_rows(extracted), "registered": _registry_rows(registered), "tolerance": tolerance,
    }, conn)
    validated = [
        {"extracted": extracted[row["extracted_index"]], "registered": registered[row["registered_index"]],
         "reasons": row["reasons"]}
        for row in rows if row["registered_index"] is not None
    ]
    missing = [extracted[row["extracted_index"]] for row in rows if row["registered_index"] is None]
    return validated, missing


def _registry_rows(invoices: list[Invoice]) -> list[dict[str, Any]]:
    """Serialize the invoice fields used by the ERP validation function."""
    return [
        {"idx": index, "number": compact(invoice.number), "tax_id": compact(invoice.tax_id),
         "has_tax_id": bool(invoice.tax_id), "currency": currency_code(invoice.currency),
         "has_currency": bool(invoice.currency), "amounts": invoice.amounts}
        for index, invoice in enumerate(invoices)
    ]


def dedupe_payments(payments: list[Payment]) -> list[Payment]:
    """Drop repeated evidence of a payment with a reference, amount and date; first wins."""
    return _dedupe_by_identity(payments, payment_identity)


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
    return _dedupe_by_identity(invoices, invoice_identity)


def _dedupe_by_identity(records: list[_Record], identity: Callable[[_Record], str]) -> list[_Record]:
    """Keep the first record with each usable identity and retain records without one."""
    seen: set[str] = set()
    unique = []
    for record in records:
        key = identity(record)
        if key and key in seen:
            continue
        seen.add(key)
        unique.append(record)
    return unique


def invoice_fields_complete(invoice: Invoice) -> bool:
    """Return whether mandatory line fields are complete and the invoice has at least one amount to match."""
    return not invoice.missing_required_fields and bool(invoice.amounts)


def reconcile(invoices: list[Invoice], payments: list[Payment], tolerance: float | None = None, days_window: int | None = None,
              today: date | None = None, allow_future: bool = False,
              bank_charge_words: list[str] | tuple[str, ...] | None = None, *,
              conn: psycopg.Connection | None = None) -> dict[str, list[Any]]:
    """Send normalized inputs to the dbt-installed Neon rules and hydrate their result.

    Raises:
        RuntimeError: Neon is not configured.
        psycopg.Error: The dbt rules could not be executed.
    """
    result = {key: [] for key in ("matched", "review", "pending", "unidentified", "bank_charges", "no_charge", "incomplete")}
    if not invoices and not payments:
        return result
    invoice_rows = [
        {"idx": index, "amounts": invoice.amounts, "rounded_amounts": [round(amount, 2) for amount in invoice.amounts],
         "number": compact(invoice.number), "parties": fold(f"{invoice.issuer} {invoice.receiver}").split(),
         "issued": invoice.issued.isoformat() if invoice.issued else None, "currency": currency_code(invoice.currency),
         "missing_required_fields": invoice.missing_required_fields}
        for index, invoice in enumerate(invoices)
    ]
    payment_rows = [
        {"idx": index, "amount": payment.amount, "rounded_amount": round(payment.amount, 2),
         "search_reference": compact(f"{payment.text} {payment.reference}"),
         "search_text": fold(f"{payment.text} {payment.reference}"), "words": fold(payment.text).split(),
         "paid": payment.paid.isoformat() if payment.paid else None, "currency": currency_code(payment.currency),
         "direction": payment.direction}
        for index, payment in enumerate(payments)
    ]
    keywords = [fold(word).strip() for word in bank_charge_words if word.strip()] if bank_charge_words is not None else None
    rows = _execute_dbt("match", {
        "invoices": invoice_rows, "payments": payment_rows, "tolerance": tolerance, "days_window": days_window,
        "as_of": (today or date.today()).isoformat(), "allow_future": allow_future, "bank_keywords": keywords,
    }, conn)
    for row in rows:
        outcome = row["outcome"]
        invoice_index, payment_index = row["invoice_index"], row["payment_index"]
        references = {}
        if invoice_index is not None:
            references["invoice"] = invoices[invoice_index]
        if payment_index is not None:
            references["payment"] = payments[payment_index]
        if row.get("needs_attention"):
            references["needs_attention"] = True
        if outcome in ("matched", "review"):
            references.update(score=row["score"], reasons=row["reasons"])
            if outcome == "matched":
                references["confidence"] = row["confidence"]
            result[outcome].append(references)
        elif outcome == "incomplete":
            result[outcome].append(references)
        else:
            result[outcome].append(next(iter(references.values())))
    return result


def dbt_executable() -> str | None:
    """Find the installed dbt CLI on PATH or in the Windows application environment."""
    executable = shutil.which("dbt")
    if not executable and os.name == "nt":
        local = Path(os.getenv(LOCAL_APPDATA_ENV) or Path.home()) / DATA_FOLDER_NAME / "dbt-venv" / "Scripts" / "dbt.exe"
        if local.is_file():
            return str(local)
    return executable


def _run_dbt_model(request_id: str) -> None:
    """Run only the request model, with separate artifacts for concurrent invocations.

    Raises:
        RuntimeError: dbt is absent, is unconfigured, or cannot complete the request.
    """
    executable = dbt_executable()
    url = database_url()
    if not executable or not url:
        raise RuntimeError("The reconciliation dbt executable or Neon connection is unavailable.")

    try:
        options = conninfo_to_dict(url)
        env = os.environ.copy()
        env.update({
            "DBT_NEON_HOST": options["host"], "DBT_NEON_USER": options["user"],
            "DBT_NEON_PASSWORD": options.get("password", ""), "DBT_NEON_DBNAME": options["dbname"],
            # An omitted sslmode must stay negotiable: Neon URLs already say require, and the CI Postgres service has no SSL.
            "DBT_NEON_PORT": options.get("port", "5432"), "DBT_NEON_SSLMODE": options.get("sslmode") or "prefer",
            "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        })
        with TemporaryDirectory(prefix="autopilot-dbt-") as artifacts:
            completed = subprocess.run(
                [executable, "run", "--target", "neon", "--threads", "1", "--select", "config.materialized:reconciliation_request",
                 "--project-dir", str(DBT_PROJECT), "--profiles-dir", str(DBT_PROJECT),
                 "--target-path", artifacts, "--log-path", artifacts, "--vars", f"reconciliation_request_id: '{request_id}'"],
                env=env, capture_output=True, timeout=DBT_TIMEOUT_SECONDS, check=False, creationflags=NO_WINDOW,
            )
    except (OSError, KeyError, psycopg.Error, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("The reconciliation dbt process could not complete.") from exc
    if completed.returncode:
        secret = env.get("DBT_NEON_PASSWORD") or ""
        detail = b"\n".join(part for part in (completed.stdout, completed.stderr) if part).decode("utf-8", errors="replace")
        if secret:
            detail = detail.replace(secret, "[REDACTED]")
        logger.error("dbt reconciliation request %s exited with code %d: %s", request_id, completed.returncode, detail.strip())
        raise RuntimeError("The reconciliation dbt model failed.")


def _purge_stale_dbt_requests(database: psycopg.Connection) -> None:
    """Remove expired handoffs while skipping rows still locked by another writer."""
    try:
        with database.transaction():
            database.execute(
                """delete from ignite_flow.reconciliation_requests
                   where id in (
                       select id from ignite_flow.reconciliation_requests
                       where created_at < now() - make_interval(hours => %s, secs => %s)
                       for update skip locked
                   )""",
                (DBT_REQUEST_RETENTION_HOURS, DBT_TIMEOUT_SECONDS),
            )
    except psycopg.Error as exc:
        logger.warning("Could not purge expired reconciliation requests (%s)", type(exc).__name__)


def _execute_dbt(operation: str, payload: dict[str, Any], conn: psycopg.Connection | None = None) -> list[dict[str, Any]]:
    """Stage normalized inputs and read the result written by dbt.

    Raises:
        RuntimeError: dbt failed or did not write the result.
        psycopg.Error: The request or its result could not be accessed.
    """
    request_id = uuid4()
    with nullcontext(conn) if conn is not None else flow_store.connect() as database:
        insert = "insert into ignite_flow.reconciliation_requests (id, operation, payload) values (%s, %s, %s)"
        params = (request_id, operation, Jsonb(payload))
        try:
            with database.transaction():
                database.execute(insert, params)
        except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName, psycopg.errors.CheckViolation) as exc:
            if isinstance(exc, psycopg.errors.CheckViolation) and exc.diag.constraint_name != "reconciliation_requests_operation_check":
                raise
            logger.info("Initializing or updating the dbt reconciliation request table")
            with database.transaction(), database.cursor() as cursor:
                cursor.execute("select pg_advisory_xact_lock(hashtext('ignite_flow.reconciliation_requests'))")
                cursor.execute(REQUEST_SCHEMA_SQL)
            database.execute(insert, params)
        try:
            _purge_stale_dbt_requests(database)
            _run_dbt_model(request_id.hex)
            row = database.execute(
                "select result from ignite_flow.reconciliation_requests where id = %s", (request_id,),
            ).fetchone()
            if row is None or row["result"] is None:
                raise RuntimeError("dbt did not write a reconciliation result.")
            return row["result"]
        finally:
            try:
                database.execute("delete from ignite_flow.reconciliation_requests where id = %s", (request_id,))
            except psycopg.Error as exc:
                logger.warning("Could not clean reconciliation request %s (%s)", request_id, type(exc).__name__)
