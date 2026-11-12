"""Documents MCP server: Ignite API extraction, payment reconciliation, contracts and images.

Every file is classified (Gemini, or the file name when Gemini is unavailable), extracted
with the matching Ignite API template and kept in a ledger (`<data>/documents/ledger.json`,
keyed by file hash, so a file is never extracted twice). Invoices are reconciled against
bank statements, payment receipts or payment spreadsheets into an Excel report. Contracts
go to a registry with their end and notice dates; `contracts_due` warns before they expire.
`process_inbox` does all of it on its own for every new file dropped in the inbox folder
(the engine runs it as a watcher and emails what it did).
"""

import asyncio
import csv
import hashlib
import imaplib
import json
import os
import re
import socket
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import openpyxl
import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from openpyxl.styles import Font
from psycopg import sql

from backend.core.settings import get_settings
from backend.core.tuning import tuning
from backend.tools import memory
from mcp_servers.business import database_server, flow_store, ignite_client, payment_inbox, reconciliation, vision
from mcp_servers.shared.common import confine, server_data_dir, setup_server_logging

REPORTS_DIR_ENV = "AUTOPILOT_DOCUMENTS_REPORTS"
"""Env var with the folder for reconciliation reports (default ~/Documents/Autopilot/Reportes)."""

INBOX_DIR_ENV = "AUTOPILOT_DOCUMENTS_INBOX"
"""Env var with the documents inbox folder (default ~/Documents/Autopilot/Entrada)."""

logger = setup_server_logging("documents")

READ = ToolAnnotations(read_only_hint=True)
"""Reads files and sends them to the user's own Ignite API / Gemini; changes nothing of the user's."""

REVERSIBLE_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Writes Autopilot's registries and new report files (policy: auto)."""

DOCUMENT_TYPES = {
    "factura": ("Invoice_Standard", "Factura, boleta o recibo por honorarios (venta o compra)"),
    "estado_cuenta": ("Bank_Statement", "Estado de cuenta o extracto bancario con movimientos"),
    "comprobante_pago": ("Payment_Receipt", "Voucher, constancia de transferencia o comprobante de pago"),
    "orden_compra": ("Purchase_Order", "Orden de compra"),
    "contrato_laboral": ("Employment_Contract", "Contrato de trabajo"),
    "contrato": ("", "Cualquier otro contrato o acuerdo (arrendamiento, servicios, confidencialidad…)"),
    "documento_identidad": ("Identity_Document", "DNI, pasaporte, carnet u otro documento de identidad"),
    "guia_remision": ("Bill_of_Lading", "Guía de remisión o conocimiento de embarque"),
    "receta_medica": ("Medical_Prescription", "Receta médica"),
    "declaracion_impuestos": ("Tax_Return", "Declaración de impuestos"),
    "cv": ("Resume_CV", "Currículum vitae"),
    "pagos_excel": ("", "Hoja de cálculo o CSV con pagos/movimientos"),
    "imagen": ("", "Foto o imagen que no es un documento"),
    "otro": ("", "Cualquier otro archivo"),
}
"""Document types Autopilot recognizes: Ignite API template ('' = handled without a template) and description."""

TEMPLATE_FIELDS = {
    "Invoice_Standard": (
        "Numero_Factura, Fecha_Factura (DD/MM/YYYY), Emisor, Receptor, RFC_Emisor, Moneda, Subtotal, IVA, "
        "Descripcion, Cantidad, Precio_Unitario, Importe_Total (una fila por ítem)"
    ),
    "Bank_Statement": (
        "Fecha_Movimiento (DD/MM/YYYY), Descripcion_Transaccion, Deposito, Retiro, Referencia_Movimiento, "
        "Saldo_Parcial, Tipo_Movimiento, Moneda (una fila por movimiento)"
    ),
    "Payment_Receipt": "Referencia_Pago, fecha_pago (DD/MM/YYYY), Monto_Total, Estado_Transaccion, Pagador, Beneficiario, Metodo_Pago, Concepto, Moneda",
}
"""Field lists used when Gemini extracts a document Ignite API cannot take (e.g. a photo of an invoice)."""

NAME_HINTS = (
    (("factura", "invoice", "boleta", "fact-", "f001", "e001", "rhe"), "factura"),
    (("estado de cuenta", "estado_cuenta", "extracto", "statement", "movimientos"), "estado_cuenta"),
    (("voucher", "comprobante", "constancia", "transferencia", "receipt", "yape", "plin"), "comprobante_pago"),
    (("orden de compra", "orden_compra", "purchase order"), "orden_compra"),
    (("contrato de trabajo", "contrato laboral", "employment"), "contrato_laboral"),
    (("contrato", "contract", "acuerdo", "convenio", "adenda"), "contrato"),
    (("dni", "pasaporte", "passport", "carnet"), "documento_identidad"),
)
"""File-name keywords used to classify when Gemini is not available."""

SUPPORTED_SUFFIXES = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".docx", ".xlsx", ".xlsm", ".csv", ".txt")
"""Files the inbox and the reconciliation accept."""

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp")
"""Image files."""

TABLE_SUFFIXES = (".xlsx", ".xlsm", ".csv")
"""Spreadsheets read locally as payment tables."""

INBOX_BATCH = tuning("documents_server", "inbox_batch")
"""Files processed per inbox run (keeps each run under the tool timeout)."""

CONTRACT_MILESTONES = (30, 7, 1)
"""Days before an end or notice date at which a contract alert is sent (once each)."""

TEMPLATE_KINDS = {"Invoice_Standard": "factura", "Bank_Statement": "estado_cuenta", "Payment_Receipt": "comprobante_pago"}
"""Document kind of an Ignite API extraction made by another client (by its template)."""

REJECT_LABELS = {
    "spam": "spam", "no_attachment": "no attachments", "not_payment": "not a payment document",
    "corrupt": "damaged file", "virus": "the antivirus found a threat", "unsupported": "file too large or not supported",
    "duplicate": "duplicate",
}
"""Readable reject reasons (English tool output; the model answers in the user's language)."""

EXTERNAL_BATCH = tuning("documents_server", "external_batch")
"""Ignite API extractions from other clients adopted per run."""

SOURCE_ROW_LIMIT = tuning("documents_server", "source_row_limit")
"""Rows read from a database reconciliation source."""

SQL_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
"""Plain SQL identifier (SQLite table names cannot be bound as parameters)."""

FLOW_LEASE = "payment_flow"
"""Neon lease that keeps one payment-flow writer at a time across the desktop and the cloud nodes."""

FLOW_LEASE_MARGIN_SECONDS = tuning("documents_server", "flow_lease_margin_seconds")
"""Lease time added to the longest tool call, so a pass never outlives its lease."""

LOCAL_SOURCE_PREFIXES = ("sqlserver:", "sqlite:")
"""Database sources that live on the user's PC (Neon sources are reachable from every node)."""

REPORT_LANGUAGES = ("en", "es")
"""Languages the reconciliation result has texts for (the default comes from AUTOPILOT_REPORT_LANGUAGE)."""

_R = reconciliation
"""Short alias for the scoring constants quoted in the report texts."""

REPORT_TEXT: dict[str, dict[str, Any]] = {
    "en": {
        "sheets": {"matched": "Matched", "review": "Review", "pending": "Pending invoices", "unidentified": "Unidentified payments",
                   "bank_charges": "Bank charges", "no_charge": "No amount due", "rules": "Criteria", "validation": "Validation"},
        "matched": ["Invoice", "Issuer", "Invoice date", "Invoice total", "Payment date", "Payment amount", "Reference",
                    "Payment detail", "Score", "Confidence", "Reasons", "Invoice file", "Payment file"],
        "review": ["Invoice", "Invoice total", "Payment amount", "Payment date", "Payment detail", "Score", "Reasons"],
        "pending": ["Invoice", "Issuer", "Receiver", "Date", "Total", "Currency", "File"],
        "payments": ["Date", "Amount", "Direction", "Reference", "Detail", "File"],
        "no_charge_header": ["Invoice", "Issuer", "Date", "Total", "Currency", "File"],
        "rules_header": ["Rule", "Points or threshold"],
        "validation": ["Result", "Extracted invoice", "Extracted total", "File", "Registered invoice", "Registered total", "Supplier", "Reasons"],
        "confirmed": "Confirmed", "not_registered": "NOT REGISTERED", "not_in_system": "not in your system",
        "rules": [
            ["Amount equals an invoice total (tolerance 0.01 or 0.1%)", f"+{_R.SCORE_AMOUNT}"],
            ["Invoice number in the payment description or reference", f"+{_R.SCORE_REFERENCE}"],
            ["Supplier name in the payment detail", f"+{_R.SCORE_PARTY}"],
            ["Payment date inside the window (5 days before to 60 after the invoice)", f"+{_R.SCORE_DATE}"],
            ["Payment date outside the window", f"-{_R.PENALTY_DATE}"],
            ["Matched: minimum score and equal amount", f">= {_R.MATCH_THRESHOLD}"],
            ["High confidence (otherwise medium)", f">= {_R.HIGH_CONFIDENCE}"],
            ["Review: middle score, no equal amount, or a future-dated payment", f"{_R.REVIEW_THRESHOLD} to {_R.MATCH_THRESHOLD - 1}, or the rule"],
            ["Assignment", "one to one, highest score first"],
            ["Bank charge", "unmatched movement with commission, account maintenance, ITF, fees or interest"],
        ],
        "summary": "Reconciliation: {matched} matched, {review} to review, {pending} invoices pending payment, "
                   "{unidentified} unidentified payments, {bank} bank charges.",
        "report": "Report: {path}",
        "criterion": "Criterion: matched with >= {threshold} points and an equal amount (high >= {high}); future-dated payments go to review.",
        "cross": "Cross with your system: {validated} extracted invoice(s) confirmed, {missing} not registered.",
        "confirmed_line": "☑ {number} confirmed in your system ({reasons})",
        "missing_line": "⚠ {number} ({total}) arrived but is NOT registered in your system",
        "matched_line": "✔ {number} ({total}) ↔ payment {amount} on {date} [{confidence}, {score} pts: {reasons}]",
        "review_line": "🔎 Review: {number} ({total}) ↔ payment {amount} on {date} [{score} pts: {reasons}]",
        "pending_line": "⏳ Pending: {number} · {issuer} · {total} {currency}",
        "bank_line": "🏦 Bank charge: {detail} · {amount} on {date}",
        "no_charge_line": "∅ No amount due: {number} · {issuer} · 0.00 {currency}",
        "waiting": "Reconciliation on hold: missing {missing}.",
        "deferred": "Reconciliation waits for your PC: it crosses with {sources}, which only the desktop can read.",
        "missing_invoices": "invoices",
        "missing_payments": "payments (receipts, bank statements or a registered source)",
        "file": "Reconciliation",
    },
    "es": {
        "sheets": {"matched": "Conciliados", "review": "Revisar", "pending": "Facturas pendientes", "unidentified": "Pagos sin identificar",
                   "bank_charges": "Gastos bancarios", "no_charge": "Sin importe", "rules": "Criterios", "validation": "Validación"},
        "matched": ["Factura", "Emisor", "Fecha factura", "Total factura", "Fecha pago", "Monto pago", "Referencia",
                    "Detalle pago", "Puntaje", "Confianza", "Motivos", "Archivo factura", "Archivo pago"],
        "review": ["Factura", "Total factura", "Monto pago", "Fecha pago", "Detalle pago", "Puntaje", "Motivos"],
        "pending": ["Factura", "Emisor", "Receptor", "Fecha", "Total", "Moneda", "Archivo"],
        "payments": ["Fecha", "Monto", "Tipo", "Referencia", "Detalle", "Archivo"],
        "no_charge_header": ["Factura", "Emisor", "Fecha", "Total", "Moneda", "Archivo"],
        "rules_header": ["Regla", "Puntos o umbral"],
        "validation": ["Resultado", "Factura extraída", "Total extraído", "Archivo", "Factura registrada", "Total registrado", "Proveedor", "Motivos"],
        "confirmed": "Confirmada", "not_registered": "NO REGISTRADA", "not_in_system": "no existe en tu sistema",
        "rules": [
            ["Monto igual a un total de la factura (tolerancia 0.01 o 0.1 %)", f"+{_R.SCORE_AMOUNT}"],
            ["N° de factura en la descripción o referencia del pago", f"+{_R.SCORE_REFERENCE}"],
            ["Nombre del proveedor en el detalle del pago", f"+{_R.SCORE_PARTY}"],
            ["Fecha de pago dentro de la ventana (5 días antes a 60 después de la factura)", f"+{_R.SCORE_DATE}"],
            ["Fecha de pago fuera de la ventana", f"-{_R.PENALTY_DATE}"],
            ["Conciliada: puntaje mínimo y monto igual", f">= {_R.MATCH_THRESHOLD}"],
            ["Confianza alta (si no, media)", f">= {_R.HIGH_CONFIDENCE}"],
            ["Para revisar: puntaje intermedio, sin monto igual o pago con fecha futura", f"{_R.REVIEW_THRESHOLD} a {_R.MATCH_THRESHOLD - 1}, o la regla"],
            ["Asignación", "uno a uno, de mayor a menor puntaje"],
            ["Gasto bancario", "movimiento sin factura con comisión, mantenimiento de cuenta, ITF, portes o intereses"],
        ],
        "summary": "Conciliación: {matched} conciliadas, {review} para revisar, {pending} facturas pendientes de pago, "
                   "{unidentified} pagos sin identificar, {bank} gastos bancarios.",
        "report": "Reporte: {path}",
        "criterion": "Criterio: conciliada con >= {threshold} puntos y el monto igual (alta >= {high}); los pagos con fecha futura van a revisión.",
        "cross": "Cruce con tu sistema: {validated} factura(s) extraída(s) confirmada(s), {missing} no registrada(s).",
        "confirmed_line": "☑ {number} confirmada en tu sistema ({reasons})",
        "missing_line": "⚠ {number} ({total}) llegó pero NO está registrada en tu sistema",
        "matched_line": "✔ {number} ({total}) ↔ pago {amount} del {date} [{confidence}, {score} pts: {reasons}]",
        "review_line": "🔎 Revisar: {number} ({total}) ↔ pago {amount} del {date} [{score} pts: {reasons}]",
        "pending_line": "⏳ Pendiente: {number} · {issuer} · {total} {currency}",
        "bank_line": "🏦 Gasto bancario: {detail} · {amount} del {date}",
        "no_charge_line": "∅ Sin importe a pagar: {number} · {issuer} · 0.00 {currency}",
        "waiting": "Conciliación en espera: faltan {missing}.",
        "deferred": "La conciliación espera a tu PC: cruza con {sources}, que solo el escritorio puede leer.",
        "missing_invoices": "facturas",
        "missing_payments": "pagos (comprobantes, estados de cuenta o una fuente registrada)",
        "file": "Conciliacion",
        "words": {
            _R.REASON_AMOUNT: "monto", _R.REASON_NUMBER: "n° de factura", _R.REASON_TAX_ID: "RUC", _R.REASON_PARTY: "contraparte",
            _R.REASON_DATE: "fecha", _R.REASON_LATE: "fecha fuera de plazo", _R.FUTURE_PAYMENT_REASON: "fecha de pago futura",
            "high": "alta", "medium": "media", "incoming": "ingreso", "outgoing": "egreso",
        },
    },
}
"""Every text of the reconciliation result (Excel workbook, summary, Neon run summary) in English and Spanish."""

DIRECTION_WORDS = {"ingreso": "incoming", "egreso": "outgoing"}
"""Payment directions (stored in Spanish by the parsers) as English words."""

_flow_schema_ready = False
"""True once the shared schema was ensured in this server process."""

_flow_lock = asyncio.Lock()
"""One payment-flow pass at a time: the watcher and a chat request share this server process."""

_last_flow = {"text": ""}
"""Output of the latest payment-flow pass, handed to a request that waited behind it."""

PROCESS_TAG = uuid.uuid4().hex[:8]
"""Random tag that makes this process's lease holder id unique across nodes."""

_last_pending = {"text": ""}
"""Output of the latest `reconcile_pending` run, so an unchanged 'on hold' result is not reported every cycle."""

server = MCPServer("documents", instructions="Documents through Ignite API: invoices, payment reconciliation, contracts and images.")


def data_folder() -> Path:
    """Return `<data>/documents`, creating it."""
    folder = server_data_dir() / "documents"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def autopilot_folder(env_name: str, default_leaf: str) -> Path:
    """Return a user folder (inbox/reports): env override or ~/Documents/Autopilot/<leaf>, created."""
    raw = os.getenv(env_name, "").strip()
    folder = Path(raw).expanduser() if raw else Path.home() / "Documents" / "Autopilot" / default_leaf
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _load(name: str, root_key: str) -> dict[str, Any]:
    """Load a registry JSON from the data folder ({root_key: {}} when missing)."""
    path = data_folder() / name
    if not path.is_file():
        return {root_key: {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("%s unreadable, starting empty: %s", name, exc)
        return {root_key: {}}
    data.setdefault(root_key, {})
    return data


def _save(name: str, data: dict[str, Any]) -> None:
    """Persist a registry JSON in the data folder."""
    try:
        (data_folder() / name).write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    except OSError as exc:
        raise ToolError(f"No pude guardar {name}: {exc}") from exc


def load_ledger() -> dict[str, Any]:
    """Return the documents ledger."""
    return _load("ledger.json", "documents")


def save_ledger(ledger: dict[str, Any]) -> None:
    """Persist the documents ledger."""
    _save("ledger.json", ledger)


def load_contracts() -> dict[str, Any]:
    """Return the contracts registry."""
    return _load("contracts.json", "contracts")


def save_contracts(registry: dict[str, Any]) -> None:
    """Persist the contracts registry."""
    _save("contracts.json", registry)


def file_hash(path: Path) -> str:
    """SHA-256 of a file's bytes (ledger key)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def classify_by_name(path: Path) -> str:
    """Guess the document type from the file name and extension."""
    if path.suffix.lower() in TABLE_SUFFIXES:
        return "pagos_excel"
    name = path.stem.lower().replace("_", " ")
    for keywords, doc_type in NAME_HINTS:
        if any(keyword in name for keyword in keywords):
            return doc_type
    return "imagen" if path.suffix.lower() in IMAGE_SUFFIXES else "otro"


async def classify(path: Path) -> str:
    """Classify a file: spreadsheets locally, otherwise Gemini (file name as fallback)."""
    if path.suffix.lower() in TABLE_SUFFIXES:
        return "pagos_excel"
    if vision.available():
        try:
            labels = {key: description for key, (_, description) in DOCUMENT_TYPES.items() if key != "pagos_excel"}
            return await vision.classify(path, labels)
        except ToolError as exc:
            logger.warning("Gemini classification failed for %s: %s", path.name, exc)
    return classify_by_name(path)


def read_table(path: Path) -> list[list[Any]]:
    """Read the first sheet of an xlsx or a csv as a list of rows (raises ToolError when unreadable)."""
    try:
        if path.suffix.lower() == ".csv":
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t") if text.strip() else csv.excel
            return [row for row in csv.reader(text.splitlines(), dialect)]
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            return [list(row) for row in book.worksheets[0].iter_rows(values_only=True)]
        finally:
            book.close()
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        logger.error("Cannot read table %s: %s", path.name, exc)
        raise ToolError(f"No pude leer {path.name}: {exc}") from exc


async def extract_rows(path: Path, template: str) -> tuple[list[dict[str, Any]], str]:
    """Extract rows with Ignite API; photos Ignite API cannot template fall back to Gemini. Returns (rows, via)."""
    try:
        response = await ignite_client.extract(path, template)
        rows = ignite_client.normalize_rows(response.get("extracted_info"))
        if rows:
            return rows, "ignite"
        logger.warning("Ignite API returned no rows for %s", path.name)
    except ToolError as exc:
        if not (vision.available() and template in TEMPLATE_FIELDS):
            raise
        logger.warning("Ignite API failed for %s (%s); using Gemini", path.name, exc)
    if vision.available() and template in TEMPLATE_FIELDS:
        prompt = f"Extrae del documento un JSON {{\"rows\": [...]}} con estos campos por fila: {TEMPLATE_FIELDS[template]}. Usa \"\" si falta."
        answer = await vision.generate_json(path, prompt)
        rows = [row for row in answer.get("rows") or [] if isinstance(row, dict)]
        return rows, "gemini"
    return [], "ignite"


async def process_file(path: Path, doc_type: str = "auto", ledger: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify, extract and record one file in the ledger (cached by hash). Returns the ledger entry."""
    own_ledger = ledger is None
    ledger = ledger if ledger is not None else load_ledger()
    sha = file_hash(path)
    cached = ledger["documents"].get(sha)
    if cached and (doc_type in ("auto", cached.get("type"))):
        return cached
    kind = doc_type if doc_type in DOCUMENT_TYPES and doc_type != "auto" else await classify(path)
    template = DOCUMENT_TYPES[kind][0]
    entry: dict[str, Any] = {
        "sha": sha, "name": path.name, "path": str(path), "type": kind, "template": template,
        "at": datetime.now().isoformat(timespec="seconds"), "rows": [], "via": "", "summary": "",
    }
    if kind == "pagos_excel":
        entry["table"] = [[str(cell) if cell is not None else "" for cell in row] for row in read_table(path)]
        entry["via"] = "excel"
        entry["summary"] = f"{len(entry['table'])} filas"
    elif template:
        entry["rows"], entry["via"] = await extract_rows(path, template)
        entry["summary"] = f"{len(entry['rows'])} fila(s) extraídas con {template}"
    elif kind == "contrato":
        entry["contract"] = await vision.extract_contract(path) if vision.available() else {}
        entry["via"] = "gemini"
        entry["summary"] = "contrato analizado"
    elif kind == "imagen" and vision.available():
        prompt = "Describe en español qué hay en la imagen, lista objetos y personas visibles y transcribe cualquier texto. Máximo 8 líneas."
        entry["summary"] = (await vision.generate(path, prompt))[:1500]
        entry["via"] = "gemini"
    ledger["documents"][sha] = entry
    if own_ledger:
        save_ledger(ledger)
    logger.info("Processed %s as %s (%s)", path.name, kind, entry["via"])
    return entry


def expand_paths(items: list[str]) -> list[Path]:
    """Confine each path; folders expand to their supported files (non-recursive)."""
    files: list[Path] = []
    for item in items:
        target = confine(item)
        if target.is_dir():
            files.extend(sorted(p for p in target.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES))
        elif target.is_file():
            files.append(target)
        else:
            raise ToolError(f"No existe {target}.")
    return files


def rows_text(rows: list[dict[str, Any]], limit: int = 30) -> str:
    """Render extracted rows as 'Field: value' blocks."""
    blocks = []
    for index, row in enumerate(rows[:limit], 1):
        values = [f"{k}: {reconciliation.clean(v)}" for k, v in row.items() if reconciliation.clean(v)]
        blocks.append(f"Fila {index}: " + " · ".join(values))
    more = f"\n… {len(rows) - limit} filas más" if len(rows) > limit else ""
    return "\n".join(blocks) + more if blocks else "(sin datos extraídos)"


def ledger_invoices(entries: list[dict[str, Any]]) -> list[reconciliation.Invoice]:
    """Invoices from ledger entries."""
    invoices = []
    for entry in entries:
        if entry.get("type") == "factura":
            invoice = reconciliation.invoice_from_rows(entry.get("rows") or [], entry["name"])
            if invoice and invoice.amounts:
                invoices.append(invoice)
    return invoices


def ledger_payments(entries: list[dict[str, Any]]) -> list[reconciliation.Payment]:
    """Payments from ledger entries (statements, receipts and payment spreadsheets)."""
    payments: list[reconciliation.Payment] = []
    for entry in entries:
        kind = entry.get("type")
        try:
            if kind == "estado_cuenta":
                payments.extend(reconciliation.payments_from_statement(entry.get("rows") or [], entry["name"]))
            elif kind == "comprobante_pago":
                payments.extend(reconciliation.payments_from_receipt(entry.get("rows") or [], entry["name"]))
            elif kind == "pagos_excel":
                payments.extend(reconciliation.payments_from_table(entry.get("table") or [], entry["name"]))
        except ValueError as exc:
            logger.warning("Payments not read from %s: %s", entry.get("name"), exc)
    return payments


def _fmt_date(value: date | None) -> str:
    """DD/MM/YYYY or ''."""
    return value.strftime("%d/%m/%Y") if value else ""


def report_language(language: str) -> str:
    """The requested language, else AUTOPILOT_REPORT_LANGUAGE; one of REPORT_LANGUAGES (the first when unknown)."""
    chosen = (language or get_settings().report_language or "").strip().lower()[:2]
    return chosen if chosen in REPORT_LANGUAGES else REPORT_LANGUAGES[0]


def say(language: str, word: str) -> str:
    """A reason, confidence or direction in the report language (stored in English, directions in Spanish)."""
    if language == "es":
        return REPORT_TEXT["es"]["words"].get(word, word)
    return DIRECTION_WORDS.get(word, word)


def say_all(language: str, words: list[str]) -> str:
    """Comma-separated reasons in the report language."""
    return ", ".join(say(language, word) for word in words)


def write_report(result: dict[str, list[Any]], target: Path, validation: tuple[list[dict[str, Any]], list[Any]] | None = None,
                 language: str = "") -> Path:
    """Write the reconciliation to an Excel workbook (matched, review, pending invoices, unidentified payments, bank charges,
    no amount due, criteria, plus validation when extracted invoices were crossed with the user's registered invoices).
    English unless `language` is 'es'."""
    lang = report_language(language)
    text = REPORT_TEXT[lang]
    names = text["sheets"]
    book = openpyxl.Workbook()
    sheets = {
        names["matched"]: (
            text["matched"],
            [[m["invoice"].number, m["invoice"].issuer, _fmt_date(m["invoice"].issued), m["invoice"].total, _fmt_date(m["payment"].paid),
              m["payment"].amount, m["payment"].reference, m["payment"].text, m["score"], say(lang, m["confidence"]), say_all(lang, m["reasons"]),
              m["invoice"].source, m["payment"].source]
             for m in result["matched"]],
        ),
        names["review"]: (text["review"],
                          [[m["invoice"].number, m["invoice"].total, m["payment"].amount, _fmt_date(m["payment"].paid), m["payment"].text, m["score"],
                            say_all(lang, m["reasons"])] for m in result["review"]]),
        names["pending"]: (text["pending"],
                           [[i.number, i.issuer, i.receiver, _fmt_date(i.issued), i.total, i.currency, i.source] for i in result["pending"]]),
        names["unidentified"]: (text["payments"],
                                [[_fmt_date(p.paid), p.amount, say(lang, p.direction), p.reference, p.text, p.source] for p in result["unidentified"]]),
    }
    if result.get("bank_charges"):
        sheets[names["bank_charges"]] = (text["payments"], [[_fmt_date(p.paid), p.amount, say(lang, p.direction), p.reference, p.text, p.source]
                                                            for p in result["bank_charges"]])
    if result.get("no_charge"):
        sheets[names["no_charge"]] = (text["no_charge_header"],
                                      [[i.number, i.issuer, _fmt_date(i.issued), i.total, i.currency, i.source] for i in result["no_charge"]])
    sheets[names["rules"]] = (text["rules_header"], text["rules"])
    if validation is not None:
        validated, missing = validation
        sheets[names["validation"]] = (
            text["validation"],
            [[text["confirmed"], v["extracted"].number, v["extracted"].total, v["extracted"].source, v["registered"].number, v["registered"].total,
              v["registered"].issuer, say_all(lang, v["reasons"])] for v in validated]
            + [[text["not_registered"], i.number, i.total, i.source, "", "", i.issuer, text["not_in_system"]] for i in missing],
        )
    book.remove(book.active)
    for title, (header, rows) in sheets.items():
        sheet = book.create_sheet(title)
        sheet.append(header)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in rows:
            sheet.append(row)
        for column in sheet.columns:
            width = max((len(str(c.value or "")) for c in column), default=8)
            sheet.column_dimensions[column[0].column_letter].width = min(max(10, width + 2), 50)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        book.save(target)
    except OSError as exc:
        raise ToolError(f"No pude guardar el reporte {target.name} (¿está abierto en Excel?): {exc}") from exc
    return target


def summarize(result: dict[str, list[Any]], report: Path, validation: tuple[list[dict[str, Any]], list[Any]] | None = None,
              language: str = "") -> str:
    """Short text summary of a reconciliation (with the cross against registered invoices when there was one); English unless 'es'."""
    lang = report_language(language)
    text = REPORT_TEXT[lang]

    def money(value: float) -> str:
        """Amount with thousands separators."""
        return f"{value:,.2f}"

    lines = [
        text["summary"].format(matched=len(result["matched"]), review=len(result["review"]), pending=len(result["pending"]),
                               unidentified=len(result["unidentified"]), bank=len(result.get("bank_charges", []))),
        text["report"].format(path=report),
        text["criterion"].format(threshold=reconciliation.MATCH_THRESHOLD, high=reconciliation.HIGH_CONFIDENCE),
    ]
    if validation is not None:
        validated, missing = validation
        lines.append(text["cross"].format(validated=len(validated), missing=len(missing)))
        lines += [text["confirmed_line"].format(number=v["extracted"].number, reasons=say_all(lang, v["reasons"])) for v in validated[:10]]
        lines += [text["missing_line"].format(number=i.number or i.source, total=money(i.total)) for i in missing[:10]]
    for m in result["matched"][:10]:
        lines.append(text["matched_line"].format(
            number=m["invoice"].number or m["invoice"].source, total=money(m["invoice"].total), amount=money(m["payment"].amount),
            date=_fmt_date(m["payment"].paid), confidence=say(lang, m["confidence"]), score=m["score"], reasons=say_all(lang, m["reasons"])))
    for m in result["review"][:10]:
        lines.append(text["review_line"].format(
            number=m["invoice"].number or m["invoice"].source, total=money(m["invoice"].total), amount=money(m["payment"].amount),
            date=_fmt_date(m["payment"].paid), score=m["score"], reasons=say_all(lang, m["reasons"])))
    for i in result["pending"][:10]:
        lines.append(text["pending_line"].format(number=i.number or i.source, issuer=i.issuer, total=money(i.total), currency=i.currency))
    for p in result.get("bank_charges", [])[:10]:
        lines.append(text["bank_line"].format(detail=p.text or p.reference, amount=money(p.amount), date=_fmt_date(p.paid)))
    for i in result.get("no_charge", [])[:10]:
        lines.append(text["no_charge_line"].format(number=i.number or i.source, issuer=i.issuer, currency=i.currency))
    return "\n".join(lines)


async def run_reconciliation(entries: list[dict[str, Any]], output: Path, tolerance: float, days_window: int,
                             language: str = "") -> tuple[dict[str, list[Any]], Path]:
    """Reconcile the invoices and payments among ledger entries and write the report."""
    invoices, payments = ledger_invoices(entries), ledger_payments(entries)
    if not invoices:
        raise ToolError("No invoices with readable amounts to reconcile.")
    if not payments:
        raise ToolError("No payments (bank statement, receipts or payments spreadsheet) to reconcile.")
    result = reconciliation.reconcile(invoices, payments, tolerance, days_window, bank_charge_words=get_settings().bank_charge_keywords)
    return result, write_report(result, output, language=language)


def default_report(language: str = "") -> Path:
    """Path of a new timestamped reconciliation report in the reports folder."""
    name = REPORT_TEXT[report_language(language)]["file"]
    return autopilot_folder(REPORTS_DIR_ENV, "Reportes") / f"{name}_{datetime.now():%Y%m%d_%H%M}.xlsx"


@server.tool(annotations=READ)
def document_types() -> str:
    """List the document types Autopilot recognizes and the Ignite API template used for each."""
    lines = [f"{key}: {description}" + (f" → Ignite API {template}" if template else "") for key, (template, description) in DOCUMENT_TYPES.items()]
    return "\n".join(lines) + f"\nBandeja automática: {autopilot_folder(INBOX_DIR_ENV, 'Entrada')}"


@server.tool(annotations=READ)
async def extract_document(path: str, doc_type: str = "auto") -> str:
    """Extract a document with Ignite API (type 'auto' classifies it first) and return its fields."""
    target = confine(path)
    if not target.is_file():
        raise ToolError(f"No existe {target}.")
    entry = await process_file(target, doc_type)
    if entry["type"] == "pagos_excel":
        return f"{target.name}: hoja de pagos con {len(entry.get('table') or [])} filas."
    if entry.get("contract"):
        return f"{target.name} (contrato):\n" + json.dumps(entry["contract"], ensure_ascii=False, indent=1)
    if entry["type"] == "imagen":
        return f"{target.name} (imagen): {entry['summary']}"
    return f"{target.name} → {entry['type']} ({entry['via']}):\n" + rows_text(entry.get("rows") or [])


@server.tool(annotations=REVERSIBLE_WRITE)
async def reconcile_payments(invoices: list[str] | None = None, payments: list[str] | None = None, output_path: str = "",
                             tolerance: float = 0.01, days_window: int = 60, language: str = "") -> str:
    """Reconcile invoices against payments and write an Excel report.

    `invoices` / `payments` are files or folders (PDF, images, Excel/CSV of payments). When both are
    empty, everything already in the ledger (inbox and earlier extractions) is reconciled.
    The report and summary are in English; pass language='es' only when the user asks for them in Spanish.
    """
    ledger = load_ledger()
    if invoices or payments:
        entries = [await process_file(path, "factura", ledger) for path in expand_paths(invoices or [])]
        for path in expand_paths(payments or []):
            kind = "pagos_excel" if path.suffix.lower() in TABLE_SUFFIXES else "auto"
            entries.append(await process_file(path, kind, ledger))
        save_ledger(ledger)
    else:
        entries = list(ledger["documents"].values())
    output = confine(output_path) if output_path else default_report(language)
    result, report = await run_reconciliation(entries, output, tolerance, days_window, language)
    ledger["last_reconciliation"] = {"at": datetime.now().isoformat(timespec="seconds"), "report": str(report),
                                     "matched": len(result["matched"]), "pending": len(result["pending"])}
    save_ledger(ledger)
    return summarize(result, report, language=language)


def contract_record(entry: dict[str, Any], path: Path) -> dict[str, Any]:
    """Build a contracts-registry record from a ledger entry (labor contracts via Ignite API, others via Gemini)."""
    if entry["type"] == "contrato_laboral":
        row = (entry.get("rows") or [{}])[0]
        clean = reconciliation.clean
        return {"tipo": "laboral", "partes": [clean(row.get("Nombre_Empleador")), clean(row.get("Nombre_Empleado"))],
                "objeto": clean(row.get("Puesto_Trabajo")), "fecha_inicio": clean(row.get("Fecha_Inicio_Contrato")),
                "fecha_fin": clean(row.get("Fecha_Fin_Contrato")), "monto": clean(row.get("Salario_Mensual")),
                "renovacion_automatica": False, "preaviso_dias": None, "obligaciones_clave": [clean(row.get("Clausulas_Especiales"))],
                "archivo": str(path), "via": entry["via"]}
    data = dict(entry.get("contract") or {})
    data.update({"archivo": str(path), "via": entry.get("via", "gemini")})
    return data


@server.tool(annotations=REVERSIBLE_WRITE)
async def register_contract(path: str, kind: str = "auto") -> str:
    """Analyze a contract (kind 'laboral' uses Ignite API Employment_Contract; others Gemini) and add it to the contracts registry."""
    target = confine(path)
    if not target.is_file():
        raise ToolError(f"No existe {target}.")
    doc_type = "contrato_laboral" if kind == "laboral" else ("contrato" if kind != "auto" else "auto")
    entry = await process_file(target, doc_type)
    if entry["type"] not in ("contrato", "contrato_laboral"):
        entry = await process_file(target, "contrato")
    record = contract_record(entry, target)
    registry = load_contracts()
    previous = registry["contracts"].get(entry["sha"], {})
    registry["contracts"][entry["sha"]] = {**previous, **record, "alerted": previous.get("alerted", [])}
    save_contracts(registry)
    return f"Contrato registrado: {target.name}\n" + contract_line(record)


def contract_line(record: dict[str, Any]) -> str:
    """One readable line per contract."""
    parties = ", ".join(p for p in record.get("partes") or [] if p) or "partes no detectadas"
    end = record.get("fecha_fin") or "sin fecha de fin"
    renew = " · renovación automática" if record.get("renovacion_automatica") else ""
    notice = f" · preaviso {record['preaviso_dias']} días" if record.get("preaviso_dias") else ""
    return f"{record.get('tipo') or 'contrato'} · {parties} · {record.get('objeto') or ''} · vence {end}{renew}{notice} · {record.get('monto') or ''}"


@server.tool(annotations=READ)
def contracts_list() -> str:
    """List the registered contracts with parties, end date, renewal and amount."""
    contracts = load_contracts()["contracts"]
    if not contracts:
        return "No hay contratos registrados."
    return "\n".join(f"• {Path(c.get('archivo', '')).name}: {contract_line(c)}" for c in contracts.values())


def contract_deadlines(record: dict[str, Any]) -> list[tuple[str, date]]:
    """Return (label, date) for the contract's end and its notice deadline."""
    end = reconciliation.parse_date(record.get("fecha_fin"))
    if not end:
        return []
    deadlines = [("vence", end)]
    try:
        notice = int(record.get("preaviso_dias") or 0)
    except (TypeError, ValueError) as exc:
        logger.warning("Contract %s has an invalid notice period: %s", record.get("archivo"), exc)
        notice = 0
    if notice:
        deadlines.append(("último día para avisar la no renovación" if record.get("renovacion_automatica") else "último día de preaviso",
                          end - timedelta(days=notice)))
    return deadlines


@server.tool(annotations=READ)
def contracts_due(days: int = 30) -> str:
    """Report contracts whose end or notice date falls within `days` (each milestone alerted once); '' when nothing new."""
    registry = load_contracts()
    today = date.today()
    alerts, changed = [], False
    for record in registry["contracts"].values():
        for label, when in contract_deadlines(record):
            remaining = (when - today).days
            if remaining < 0 or remaining > days:
                continue
            milestone = next((m for m in CONTRACT_MILESTONES if remaining <= m), CONTRACT_MILESTONES[0])
            key = f"{label}:{when.isoformat()}:{milestone}"
            if key in record.setdefault("alerted", []):
                continue
            record["alerted"].append(key)
            changed = True
            alerts.append(f"• {Path(record.get('archivo', '')).name}: {label} el {when:%d/%m/%Y} (en {remaining} días) — {contract_line(record)}")
    if changed:
        save_contracts(registry)
    return f"{len(alerts)} aviso(s) de contratos:\n" + "\n".join(alerts) if alerts else ""


@server.tool(annotations=READ)
async def analyze_image(path: str, question: str = "", doc_type: str = "") -> str:
    """Analyze an image: an ID, bill of lading or prescription via Ignite API (doc_type), anything else with Gemini vision."""
    target = confine(path)
    if not target.is_file():
        raise ToolError(f"No existe {target}.")
    if doc_type in DOCUMENT_TYPES and DOCUMENT_TYPES[doc_type][0]:
        entry = await process_file(target, doc_type)
        return f"{target.name} → {doc_type}:\n" + rows_text(entry.get("rows") or [])
    prompt = question or "Describe en español qué hay en la imagen, detecta objetos, personas, logotipos y transcribe cualquier texto visible."
    return await vision.generate(target, prompt)


@server.tool(annotations=REVERSIBLE_WRITE)
async def process_inbox(max_files: int = INBOX_BATCH) -> str:
    """Process new files in the inbox folder on its own: classify, extract, register contracts, describe images, reconcile.

    Returns what was done ('' when the inbox has nothing new); the engine runs it as a watcher.
    """
    inbox = autopilot_folder(INBOX_DIR_ENV, "Entrada")
    ledger = load_ledger()
    known = set(ledger["documents"])
    candidates = sorted((p for p in inbox.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES and not p.name.startswith("~$")),
                        key=lambda p: p.stat().st_mtime)
    new_files = [p for p in candidates if file_hash(p) not in known][: max(1, min(max_files, 20))]
    if not new_files:
        return ""
    lines, money_docs = [], False
    for path in new_files:
        started = time.monotonic()
        try:
            entry = await process_file(path, "auto", ledger)
        except ToolError as exc:
            logger.warning("Inbox file %s not processed: %s", path.name, exc)
            lines.append(f"✖ {path.name}: {exc}")
            continue
        save_ledger(ledger)
        elapsed = time.monotonic() - started
        if entry["type"] in ("contrato", "contrato_laboral"):
            registry = load_contracts()
            registry["contracts"][entry["sha"]] = {**contract_record(entry, path), "alerted": []}
            save_contracts(registry)
            lines.append(f"📄 {path.name}: contract registered — {contract_line(registry['contracts'][entry['sha']])}")
        elif entry["type"] in ("factura", "estado_cuenta", "comprobante_pago", "pagos_excel"):
            money_docs = True
            lines.append(f"🧾 {path.name}: {entry['type']} · {entry['summary']} ({entry['via']}, {elapsed:.0f} s)")
        elif entry["type"] == "imagen":
            lines.append(f"🖼 {path.name}: {entry['summary'][:300]}")
        else:
            lines.append(f"• {path.name}: {entry['type']} · {entry['summary'] or 'saved'}")
    if money_docs:
        try:
            result, report = await run_reconciliation(list(ledger["documents"].values()), default_report(), 0.01, 60)
            lines.append("\n" + summarize(result, report))
        except ToolError as exc:
            logger.info("Inbox reconciliation skipped: %s", exc)
            lines.append(f"\nReconciliation pending: {exc}")
    remaining = len([p for p in candidates if file_hash(p) not in set(ledger["documents"])])
    if remaining:
        lines.append(f"\n{remaining} file(s) left for the next pass.")
    return f"Processed {len(new_files)} file(s) from {inbox}:\n" + "\n".join(lines)


# ---------------------------------------------------------------- Shared payment flow (Neon ignite_flow)

def ensure_flow_schema(conn: Any) -> None:
    """Create the shared schema once per server process."""
    global _flow_schema_ready
    if not _flow_schema_ready:
        flow_store.ensure_schema(conn)
        _flow_schema_ready = True


def key_fields(kind: str, rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """Amount, currency, date, counterparty and number of an extracted payment document."""
    if kind == "factura":
        invoice = reconciliation.invoice_from_rows(rows, name)
        if invoice:
            return {"amount": round(invoice.total, 2) if invoice.amounts else None, "currency": invoice.currency, "doc_date": invoice.issued,
                    "counterparty": invoice.issuer, "doc_number": invoice.number}
    if kind == "comprobante_pago":
        payments = reconciliation.payments_from_receipt(rows, name)
        if payments:
            first = payments[0]
            row = rows[0] if rows else {}
            return {"amount": round(first.amount, 2), "currency": reconciliation.clean(row.get("Moneda")), "doc_date": first.paid,
                    "counterparty": reconciliation.clean(row.get("Beneficiario") or row.get("Pagador")), "doc_number": first.reference}
    return {}


def insights(kind: str, rows: list[dict[str, Any]], fields: dict[str, Any]) -> dict[str, Any]:
    """Short facts about an extracted document, for Ignite Chat and the activity log."""
    facts: dict[str, Any] = {"rows": len(rows)}
    if kind == "estado_cuenta":
        movements = reconciliation.payments_from_statement(rows, "")
        facts.update({
            "deposits": sum(1 for m in movements if m.direction == "ingreso"),
            "deposits_total": round(sum(m.amount for m in movements if m.direction == "ingreso"), 2),
            "withdrawals": sum(1 for m in movements if m.direction == "egreso"),
            "withdrawals_total": round(sum(m.amount for m in movements if m.direction == "egreso"), 2),
        })
    elif fields:
        facts.update({k: v for k, v in fields.items() if v not in (None, "")})
    return facts


def flow_line(name: str, kind: str, fields: dict[str, Any]) -> str:
    """One readable line for an extracted payment document."""
    amount = f" · {fields['amount']:,.2f} {fields.get('currency') or ''}".rstrip() if fields.get("amount") is not None else ""
    party = f" · {fields['counterparty']}" if fields.get("counterparty") else ""
    number = f" · {fields['doc_number']}" if fields.get("doc_number") else ""
    when = f" · {_fmt_date(fields['doc_date'])}" if fields.get("doc_date") else ""
    return f"🧾 {name}: {kind}{number}{party}{amount}{when}"


async def complete_receipt(path: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fill the fields Ignite API left empty on a payment receipt (typically the amount) with Gemini; rows unchanged when it cannot."""
    if not vision.available():
        return rows
    prompt = f"Extrae del comprobante un JSON {{\"rows\": [...]}} con estos campos: {TEMPLATE_FIELDS['Payment_Receipt']}. Usa \"\" si falta."
    try:
        answer = await vision.generate_json(path, prompt)
    except ToolError as exc:
        logger.warning("Gemini could not complete receipt %s: %s", path.name, exc)
        return rows
    extra = next((row for row in answer.get("rows") or [] if isinstance(row, dict)), {})
    base = dict(rows[0]) if rows else {}
    for key, value in extra.items():
        if not reconciliation.clean(base.get(key)) and reconciliation.clean(value):
            base[key] = value
    logger.info("Receipt %s completed with Gemini (%d fields)", path.name, len(extra))
    return [base] + rows[1:]


async def complete_invoice(path: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-read with Gemini an invoice whose totals Ignite API missed; Ignite API's rows are kept when Gemini finds none either."""
    if not vision.available():
        return rows
    prompt = (f"Extrae de la factura un JSON {{\"rows\": [...]}} con una fila por línea de detalle y estos campos: "
              f"{TEMPLATE_FIELDS['Invoice_Standard']}. Usa \"\" si falta.")
    try:
        answer = await vision.generate_json(path, prompt)
    except ToolError as exc:
        logger.warning("Gemini could not complete invoice %s: %s", path.name, exc)
        return rows
    candidate = [row for row in answer.get("rows") or [] if isinstance(row, dict)]
    invoice = reconciliation.invoice_from_rows(candidate, path.name)
    if invoice and invoice.amounts:
        logger.info("Invoice %s totals completed with Gemini (%d rows)", path.name, len(candidate))
        return candidate
    return rows


async def flow_extract(conn: Any, path: Path, document_id: str, ledger: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Classify and extract one accepted attachment, store its extraction and return (kind, key fields)."""
    entry = await process_file(path, "auto", ledger)
    kind = entry["type"]
    if kind not in flow_store.PAYMENT_KINDS:
        await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "rejected", "not_payment")
        return kind, {}
    if kind == "comprobante_pago" and not reconciliation.payments_from_receipt(entry.get("rows") or [], path.name):
        entry["rows"] = await complete_receipt(path, entry.get("rows") or [])
        save_ledger(ledger)
    if kind == "factura" and not getattr(reconciliation.invoice_from_rows(entry.get("rows") or [], path.name), "amounts", None):
        entry["rows"] = await complete_invoice(path, entry.get("rows") or [])
        save_ledger(ledger)
    rows = entry.get("rows") or []
    if kind == "pagos_excel":
        rows = [{"_row": [str(c) for c in row]} for row in entry.get("table") or []]
    fields = key_fields(kind, entry.get("rows") or [], path.name)
    await asyncio.to_thread(flow_store.save_extraction, conn, document_id, {
        "template": entry.get("template") or "", "doc_kind": kind, "via": entry.get("via") or "", "rows": rows,
        "insights": insights(kind, entry.get("rows") or [], fields), **fields,
    })
    await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "extracted")
    return kind, fields


async def intake_email(conn: Any, ledger: dict[str, Any]) -> tuple[list[str], bool, str | None]:
    """Read new Gmail messages, filter them and extract the accepted attachments. Returns (lines, new payment docs, batch id).

    Where the mailbox stopped lives in Neon, shared by every node; a desktop's older local cursor seeds it once."""
    key = f"{get_settings().smtp_user}/{payment_inbox.mailbox()}"
    state = await asyncio.to_thread(flow_store.load_mailbox_state, conn, key) or _load("payment_inbox.json", "mailbox")["mailbox"]
    messages = await asyncio.to_thread(payment_inbox.fetch_new, state)
    await asyncio.to_thread(flow_store.save_mailbox_state, conn, key, state)
    fresh = [m for m in messages if not await asyncio.to_thread(flow_store.message_seen, conn, m.message_id)]
    if not fresh:
        return [], False, None
    batch_id = await asyncio.to_thread(flow_store.start_batch, conn, "email", "autopilot", f"Gmail {datetime.now():%d/%m %H:%M}")
    try:
        lines, payment_docs = await intake_messages(conn, ledger, fresh, batch_id)
    finally:
        save_ledger(ledger)
        await asyncio.to_thread(flow_store.close_batch, conn, batch_id, "processed")
    return lines, payment_docs, batch_id


async def intake_messages(conn: Any, ledger: dict[str, Any], fresh: list[Any], batch_id: str) -> tuple[list[str], bool]:
    """Record each new message, reject what does not belong in the flow and extract the accepted attachments."""
    lines, payment_docs = [], False
    folder = payment_inbox.intake_folder()
    for message in fresh:
        record = {"message_id": message.message_id, "mailbox": payment_inbox.mailbox(), "uid": message.uid, "sender": message.sender,
                  "subject": message.subject, "received_at": message.received_at, "batch_id": batch_id}
        if message.reject_reason:
            await asyncio.to_thread(flow_store.record_message, conn, {**record, "status": "rejected", "reject_reason": message.reject_reason})
            lines.append(f"✖ «{message.subject[:60]}» from {message.sender[:40]}: {REJECT_LABELS[message.reject_reason]}")
            continue
        message_row = await asyncio.to_thread(flow_store.record_message, conn, {**record, "status": "accepted"})
        lines.append(f"✉ «{message.subject[:60]}» from {message.sender[:40]}: accepted, {len(message.attachments)} attachment(s)")
        for attachment in message.attachments:
            await asyncio.to_thread(payment_inbox.store_attachment, folder, message, attachment)
            base = {"sha256": attachment.sha256, "file_name": attachment.name, "mime_type": attachment.mime_type, "size_bytes": len(attachment.data),
                    "origin": "email", "product": "autopilot", "message_id": message_row, "batch_id": batch_id,
                    "local_path": str(attachment.path or "")}
            if attachment.reject_reason:
                await asyncio.to_thread(flow_store.upsert_document, conn, {**base, "status": "rejected", "reject_reason": attachment.reject_reason})
                lines.append(f"✖ {attachment.name}: {REJECT_LABELS[attachment.reject_reason]}")
                continue
            document_id, previous = await asyncio.to_thread(flow_store.upsert_document, conn, {**base, "status": "received"})
            if previous in ("extracted", "reconciled"):
                stored = await asyncio.to_thread(flow_store.extraction_fields, conn, document_id)
                known = flow_line(attachment.name, stored["doc_kind"], stored).split(": ", 1)[1] if stored else ""
                lines.append(f"↺ {attachment.name}: already processed" + (f" ({known})" if known else ""))
                continue
            try:
                kind, fields = await flow_extract(conn, attachment.path, document_id, ledger)
            except ToolError as exc:
                logger.warning("Extraction of %s failed: %s", attachment.name, exc)
                await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
                lines.append(f"✖ {attachment.name}: Ignite API could not extract it ({exc})")
                continue
            if kind in flow_store.PAYMENT_KINDS:
                payment_docs = True
                lines.append(flow_line(attachment.name, kind, fields))
            else:
                lines.append(f"✖ {attachment.name}: {REJECT_LABELS['not_payment']} ({kind})")
    return lines, payment_docs


async def retry_stalled(conn: Any, ledger: dict[str, Any]) -> tuple[list[str], bool]:
    """Extract again the email attachments an interrupted pass left 'received'. Returns (lines, new payment docs)."""
    settings = get_settings()
    rows = await asyncio.to_thread(flow_store.stalled_documents, conn, settings.flow_retry_after_minutes, settings.flow_retry_batch)
    lines, payment_docs = [], False
    for row in rows:
        document_id, path = str(row["id"]), Path(row["local_path"])
        if not path.is_file():
            await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
            lines.append(f"✖ {row['file_name']}: the local copy is gone, could not retry")
            continue
        try:
            kind, fields = await flow_extract(conn, path, document_id, ledger)
        except ToolError as exc:
            logger.warning("Retry of %s failed: %s", row["file_name"], exc)
            await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
            lines.append(f"✖ {row['file_name']}: Ignite API could not extract it on retry ({exc})")
            continue
        if kind in flow_store.PAYMENT_KINDS:
            payment_docs = True
            lines.append(flow_line(row["file_name"], kind, fields) + " (retry of an interrupted pass)")
        else:
            lines.append(f"✖ {row['file_name']}: {REJECT_LABELS['not_payment']} ({kind})")
    if rows:
        save_ledger(ledger)
    return lines, payment_docs


async def adopt_external(conn: Any) -> tuple[list[str], bool]:
    """Bring into the flow what Ignite API processed for other clients (e.g. Ignite Chat), via its RAG tables."""
    rows = await asyncio.to_thread(flow_store.external_extractions, conn, EXTERNAL_BATCH)
    if not rows:
        return [], False
    batch_id = await asyncio.to_thread(flow_store.start_batch, conn, "ignite_api", "api", f"Ignite API {datetime.now():%d/%m %H:%M}")
    lines, payment_docs = [], False
    for row in rows:
        kind = TEMPLATE_KINDS.get(row.get("template_used") or "", "otro")
        extracted = ignite_client.normalize_rows(row.get("extracted_info"))
        document_id, _ = await asyncio.to_thread(flow_store.upsert_document, conn, {
            "sha256": f"ignite:{row['id']}", "file_name": row.get("file_name") or "documento", "mime_type": row.get("file_type") or "",
            "size_bytes": row.get("file_size_bytes") or 0, "origin": "ignite_api", "product": "api", "batch_id": batch_id, "status": "received",
        })
        fields = key_fields(kind, extracted, row.get("file_name") or "")
        await asyncio.to_thread(flow_store.save_extraction, conn, document_id, {
            "ignite_extraction_id": str(row["id"]), "template": row.get("template_used") or "", "doc_kind": kind, "via": "ignite",
            "rows": extracted, "insights": insights(kind, extracted, fields), **fields,
        })
        await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "extracted")
        if kind in flow_store.PAYMENT_KINDS:
            payment_docs = True
            lines.append(flow_line(row.get("file_name") or "document", kind, fields) + " (processed in Ignite API / Ignite Chat)")
    await asyncio.to_thread(flow_store.close_batch, conn, batch_id, "processed")
    return lines, payment_docs


def read_source(source: dict[str, Any], ledger_entries: list[dict[str, Any]]) -> tuple[list[reconciliation.Invoice], list[reconciliation.Payment]]:
    """(invoices, payments) from one user-registered source: an Excel/CSV, a folder of payment files or a database table/view.

    Raises:
        ToolError: the source cannot be read.
        ValueError: the table has no recognizable columns for its role.
    """
    label = f"{source['label'] or source['location']} [source]"
    kind, location = source["kind"], source["location"]
    if kind == "folder":
        names = {str(p) for p in expand_paths([location])}
        return [], ledger_payments([e for e in ledger_entries if e.get("path") in names])
    rows = read_table(confine(location)) if kind == "excel" else read_database_table(location)
    if source.get("role") == "invoices":
        return reconciliation.invoices_from_table(rows, label), []
    return [], reconciliation.payments_from_table(rows, label)


def read_sqlserver_table(target: str) -> list[list[Any]]:
    """Rows (header first) of `<database>.<schema>.<table or view>` on the local SQL Server, read-only.

    Raises:
        ToolError: invalid name, missing driver or unreachable server.
    """
    parts = target.split(".")
    if len(parts) != 3 or not all(SQL_IDENTIFIER.fullmatch(part) for part in parts):
        raise ToolError("Usa 'sqlserver:<base>.<esquema>.<tabla o vista>' (solo letras, números y _).")
    database, schema, table = parts
    conn = database_server.connect_sqlserver(database)
    try:
        cursor = conn.cursor()
        cursor.execute(f"select top (?) * from [{schema}].[{table}]", SOURCE_ROW_LIMIT)  # noqa: S608 — names match SQL_IDENTIFIER
        header = [column[0] for column in cursor.description]
        return [header] + [list(row) for row in cursor.fetchall()]
    except database_server.DB_ERRORS as exc:
        logger.warning("SQL Server source %s unreadable: %s", target, exc)
        raise ToolError(f"No pude leer {target} en SQL Server: {exc}") from exc
    finally:
        conn.close()


def read_database_table(location: str) -> list[list[Any]]:
    """Rows (header first) of `sqlserver:<db>.<schema>.<table>`, `neon:<schema>.<table>` or `sqlite:<file>|<table>`, read-only.

    Raises:
        ToolError: unknown location format or the table cannot be read.
    """
    engine, _, target = location.partition(":")
    if engine == "sqlserver":
        return read_sqlserver_table(target)
    try:
        if engine == "neon":
            schema, _, table = target.rpartition(".")
            with flow_store.connect(read_only=True) as conn:
                cursor = conn.execute(sql.SQL("select * from {} limit %s").format(sql.Identifier(*(p for p in (schema, table) if p))), (SOURCE_ROW_LIMIT,))
                header = [column.name for column in cursor.description]
                return [header] + [list(row.values()) for row in cursor.fetchall()]
        if engine == "sqlite":
            file_name, _, table = target.partition("|")
            if not SQL_IDENTIFIER.fullmatch(table):
                raise ToolError(f"Nombre de tabla no válido: {table!r}")
            path = confine(file_name)
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
                cursor = conn.execute(f"select * from {table} limit ?", (SOURCE_ROW_LIMIT,))  # noqa: S608 — table matches SQL_IDENTIFIER
                return [[column[0] for column in cursor.description]] + [list(row) for row in cursor.fetchall()]
    except (psycopg.Error, sqlite3.Error, RuntimeError) as exc:
        logger.warning("Reconciliation source %s unreadable: %s", location, exc)
        raise ToolError(f"No pude leer la fuente {location}: {exc}") from exc
    raise ToolError("Fuente de base de datos no reconocida: usa 'sqlserver:<base>.<esquema>.<tabla>', 'neon:<esquema>.<tabla>' o 'sqlite:<archivo>|<tabla>'.")


async def reconcile_in_flow(conn: Any, batch_id: str | None, ledger: dict[str, Any], allow_future: bool = False,
                            language: str = "") -> str:
    """Reconcile the flow's invoices against its payment documents and the user's sources; store run and matches in Neon.
    Payments dated after today go to review unless `allow_future`; the report and summary are English unless `language` is 'es'
    (match reasons are always stored in English)."""
    text = REPORT_TEXT[report_language(language)]
    sources = await asyncio.to_thread(flow_store.list_sources, conn)
    unreachable = unreachable_sources(sources)
    if unreachable:
        return text["deferred"].format(sources=", ".join(unreachable))
    documents = await asyncio.to_thread(flow_store.reconcilable_documents, conn, None)
    labels: dict[str, str] = {}
    invoices, payments = [], []
    for doc in documents:
        label = f"{doc['file_name']} [{str(doc['id'])[:8]}]"
        labels[label] = str(doc["id"])
        rows = doc["rows"] or []
        if doc["doc_kind"] == "factura":
            invoice = reconciliation.invoice_from_rows(rows, label)
            if invoice and invoice.amounts:
                invoices.append(invoice)
        elif doc["doc_kind"] == "estado_cuenta":
            payments.extend(reconciliation.payments_from_statement(rows, label))
        elif doc["doc_kind"] == "comprobante_pago":
            payments.extend(reconciliation.payments_from_receipt(rows, label))
        elif doc["doc_kind"] == "pagos_excel":
            try:
                payments.extend(reconciliation.payments_from_table([r.get("_row", []) for r in rows], label))
            except ValueError as exc:
                logger.info("Payment table %s skipped: %s", label, exc)
    source_ids: dict[str, str] = {}
    registered: list[reconciliation.Invoice] = []
    source_payments: list[reconciliation.Payment] = []
    for source in sources:
        try:
            found_invoices, found_payments = await asyncio.to_thread(read_source, source, list(ledger["documents"].values()))
        except (ToolError, ValueError) as exc:
            logger.warning("Source %s skipped: %s", source["location"], exc)
            continue
        for item in [*found_invoices, *found_payments]:
            source_ids[item.source] = str(source["id"])
        registered += found_invoices
        source_payments += found_payments
    validated, not_registered = reconciliation.validate_invoices(invoices, registered) if registered else ([], [])
    if registered:
        for pair in validated:
            labels[pair["registered"].source] = labels.get(pair["extracted"].source, "")
        invoices = registered + not_registered
    payments = reconciliation.dedupe_payments(source_payments + payments)
    if not invoices or not payments:
        return text["waiting"].format(missing=text["missing_invoices"] if not invoices else text["missing_payments"])
    result = reconciliation.reconcile(invoices, payments, 0.01, 60, allow_future=allow_future,
                                      bank_charge_words=get_settings().bank_charge_keywords)
    report = write_report(result, default_report(language), (validated, not_registered) if registered else None, language)

    def invoice_refs(invoice: reconciliation.Invoice) -> dict[str, Any]:
        """Document and source ids of an invoice, with its number and total."""
        return {"invoice_document_id": labels.get(invoice.source) or None, "invoice_source_id": source_ids.get(invoice.source),
                "invoice_number": invoice.number, "invoice_total": round(invoice.total, 2)}

    def payment_refs(payment: reconciliation.Payment) -> dict[str, Any]:
        """Document and source ids of a payment, with its amount and reference."""
        return {"payment_document_id": labels.get(payment.source) or None, "payment_source_id": source_ids.get(payment.source),
                "payment_amount": round(payment.amount, 2), "payment_reference": payment.reference}

    matches = [
        {"outcome": outcome, "score": m.get("score", 0), "reasons": ", ".join(m.get("reasons") or []), **invoice_refs(m["invoice"]), **payment_refs(m["payment"])}
        for outcome in ("matched", "review") for m in result[outcome]
    ] + [{"outcome": "pending", **invoice_refs(i)} for i in result["pending"]] + [
        {"outcome": "unidentified", **payment_refs(p)} for p in result["unidentified"]
    ] + [
        {"outcome": "bank_charge", "reasons": p.text, **payment_refs(p)} for p in result.get("bank_charges", [])
    ] + [
        {"outcome": "validated", "reasons": ", ".join(pair["reasons"]), **invoice_refs(pair["registered"]),
         "invoice_document_id": labels.get(pair["extracted"].source) or None} for pair in validated
    ] + [{"outcome": "not_in_registry", **invoice_refs(i)} for i in not_registered]
    summary = summarize(result, report, (validated, not_registered) if registered else None, language)
    await asyncio.to_thread(flow_store.save_run, conn, {
        "batch_id": batch_id, "matched": len(result["matched"]), "review": len(result["review"]), "pending": len(result["pending"]),
        "unidentified": len(result["unidentified"]), "report_path": str(report), "summary": summary[:4000],
    }, sorted(set(source_ids.values())), matches)
    if batch_id:
        await asyncio.to_thread(flow_store.close_batch, conn, batch_id, "reconciled")
    return summary


def open_flow() -> Any:
    """Connect to Neon for the flow tools (user-safe error when Neon is not configured).

    Raises:
        ToolError: Neon is not configured or unreachable.
    """
    try:
        conn = flow_store.connect()
        ensure_flow_schema(conn)
        return conn
    except (RuntimeError, psycopg.Error) as exc:
        logger.error("Shared flow store unavailable: %s", exc)
        raise ToolError(f"El flujo compartido en Neon no está disponible: {exc}") from exc


def local_only(source: dict[str, Any]) -> bool:
    """True for a source on the user's PC: a file, a folder, the local SQL Server or a SQLite file."""
    return source["kind"] in ("excel", "folder") or str(source["location"]).startswith(LOCAL_SOURCE_PREFIXES)


def unreachable_sources(sources: list[dict[str, Any]]) -> list[str]:
    """Labels of the sources this node cannot read: the PC's own when it runs in the cloud (AUTOPILOT_FLOW_READS_LOCAL_SOURCES=false)."""
    if get_settings().flow_reads_local_sources:
        return []
    return [source["label"] or source["location"] for source in sources if local_only(source)]


def lease_holder_id() -> str:
    """This process as a lease holder: host, pid and a per-process tag (containers often share 'localhost' and a low pid)."""
    return f"{socket.gethostname()}:{os.getpid()}:{PROCESS_TAG}"


@asynccontextmanager
async def flow_lease(conn: Any) -> AsyncIterator[bool]:
    """Hold the payment-flow lease in Neon while the block runs; yields False when another node holds it."""
    holder = lease_holder_id()
    seconds = get_settings().max_tool_timeout_seconds + FLOW_LEASE_MARGIN_SECONDS
    taken = await asyncio.to_thread(flow_store.acquire_lease, conn, FLOW_LEASE, holder, seconds)
    try:
        yield taken
    finally:
        if taken:
            try:
                await asyncio.to_thread(flow_store.release_lease, conn, FLOW_LEASE, holder)
            except psycopg.Error as exc:
                logger.warning("Payment-flow lease not released (it expires on its own): %s", exc)


@server.tool(annotations=REVERSIBLE_WRITE)
async def process_payment_inbox() -> str:
    """Run the payment flow once: new Gmail attachments (spam, no attachment, non-payment, corrupt and infected ones rejected),
    extraction with Ignite API, documents processed elsewhere (Ignite Chat) adopted from Ignite API's RAG, and reconciliation.

    Everything lands in the shared Neon schema ignite_flow. Returns what was done ('' when nothing new); the engine runs it as a watcher.
    Passes never overlap: a call that arrives while another pass runs waits for it and also returns that pass's output.
    """
    waited = _flow_lock.locked()
    async with _flow_lock:
        previous = _last_flow["text"] if waited else ""
        text = await payment_flow_pass()
        _last_flow["text"] = text
    if previous:
        return "\n\n".join(part for part in (f"Flow pass that finished while this call waited:\n{previous}", text) if part)
    return text


async def payment_flow_pass() -> str:
    """One pass of the payment flow (see process_payment_inbox), under the cross-node lease."""
    conn = await asyncio.to_thread(open_flow)
    try:
        async with flow_lease(conn) as taken:
            if not taken:
                holder = await asyncio.to_thread(flow_store.lease_holder, conn, FLOW_LEASE)
                logger.info("Payment-flow pass skipped: %s holds the lease", holder)
                return f"Another node ({holder}) is running a payment-flow pass; its results show in flow_status."
            return await _flow_pass_body(conn)
    finally:
        conn.close()


async def _flow_pass_body(conn: Any) -> str:
    """Intake, retries, adoption and (when something new is a payment document) reconciliation of one pass."""
    ledger = load_ledger()
    lines: list[str] = []
    closed = await asyncio.to_thread(flow_store.close_stale_batches, conn, get_settings().flow_stale_batch_minutes)
    if closed:
        logger.info("Closed %d batch(es) left open by an interrupted pass", closed)
    try:
        email_lines, email_payments, batch_id = await intake_email(conn, ledger)
    except (RuntimeError, OSError, imaplib.IMAP4.error) as exc:
        logger.warning("Payment inbox not read: %s", exc)
        email_lines, email_payments, batch_id = [f"Mailbox not read: {exc}"], False, None
    lines += email_lines
    retry_lines, retry_payments = await retry_stalled(conn, ledger)
    lines += retry_lines
    linked = await asyncio.to_thread(flow_store.link_pending_extractions, conn)
    adopted_lines, adopted_payments = await adopt_external(conn)
    lines += adopted_lines
    if email_payments or retry_payments or adopted_payments:
        lines.append("\n" + await reconcile_in_flow(conn, batch_id, ledger))
    if linked:
        logger.info("Linked %d flow extraction(s) to Ignite API's RAG", linked)
    return "Payment flow:\n" + "\n".join(lines) if lines else ""


@server.tool(annotations=REVERSIBLE_WRITE)
async def reconcile_flow(batch_id: str = "", allow_future_payments: bool = False, language: str = "") -> str:
    """Reconcile every extracted payment document in the shared flow (and the registered sources) now; stores the run in Neon.

    Payments dated after today are never confirmed automatically (they go to review); set allow_future_payments only
    when the user explicitly says those dates are right (e.g. scheduled transfers). The Excel report and the summary are
    in English; pass language='es' only when the user asks for the result in Spanish.
    """
    async with _flow_lock:
        conn = await asyncio.to_thread(open_flow)
        try:
            async with flow_lease(conn) as taken:
                if not taken:
                    holder = await asyncio.to_thread(flow_store.lease_holder, conn, FLOW_LEASE)
                    raise ToolError(f"A payment-flow pass is running on {holder}; try again in a few minutes.")
                return await reconcile_in_flow(conn, batch_id or None, load_ledger(), allow_future_payments, language)
        finally:
            conn.close()


@server.tool(annotations=REVERSIBLE_WRITE)
async def reconcile_pending() -> str:
    """Reconcile only when payment documents were extracted after the last run (e.g. by the cloud node); '' otherwise.

    The desktop runs it as a watcher, so documents the cloud took in are crossed with the PC's own sources (local SQL Server, files)."""
    async with _flow_lock:
        conn = await asyncio.to_thread(open_flow)
        try:
            if not await asyncio.to_thread(flow_store.needs_reconciliation, conn):
                return ""
            async with flow_lease(conn) as taken:
                if not taken:
                    return ""
                text = await reconcile_in_flow(conn, None, load_ledger())
        finally:
            conn.close()
    if text == _last_pending["text"]:
        return ""
    _last_pending["text"] = text
    return text


@server.tool(annotations=READ)
async def flow_status(limit: int = 5) -> str:
    """Summarize the newest batches of the shared payment flow: documents, extracted, reconciled, rejected and why."""
    conn = await asyncio.to_thread(open_flow)
    try:
        batches = await asyncio.to_thread(flow_store.batch_summaries, conn, max(1, min(limit, 20)))
    finally:
        conn.close()
    if not batches:
        return "The payment flow has no batches yet."
    lines = []
    for b in batches:
        reasons = ", ".join(f"{REJECT_LABELS.get(k, k)}: {n}" for k, n in b["reasons"].items() if k)
        lines.append(f"• {b['label']} ({b['origin']}/{b['product']}, {b['status']}): {b['documents']} documents, {b['extracted']} extracted, "
                     f"{b['reconciled']} reconciled, {b['rejected']} rejected, {b['failed']} failed" + (f" — {reasons}" if reasons else ""))
    return "\n".join(lines)


@server.tool(annotations=REVERSIBLE_WRITE)
async def register_reconciliation_source(kind: str, location: str, label: str = "", role: str = "payments") -> str:
    """Register a source the flow reconciliation crosses extractions with: kind 'excel' (xlsx/csv), 'folder' (payment files)
    or 'database' ('sqlserver:<db>.<schema>.<table or view>', 'neon:<schema>.<table>' or 'sqlite:<file>|<table>').

    role 'payments' = bank movements / payment records; role 'invoices' = invoices registered in the user's system
    (extracted invoices are validated against them and they become the invoices to collect payments for)."""
    if kind not in ("excel", "folder", "database"):
        raise ToolError("kind debe ser 'excel', 'folder' o 'database'.")
    if role not in ("payments", "invoices"):
        raise ToolError("role debe ser 'payments' o 'invoices'.")
    if kind in ("excel", "folder"):
        location = str(confine(location))
    source = {"kind": kind, "location": location, "label": label, "role": role}
    try:
        invoices, payments = await asyncio.to_thread(read_source, source, list(load_ledger()["documents"].values()))
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    conn = await asyncio.to_thread(open_flow)
    try:
        source_id = await asyncio.to_thread(flow_store.register_source, conn, kind, location, label, role)
    finally:
        conn.close()
    found = f"{len(invoices)} factura(s)" if role == "invoices" else f"{len(payments)} pago(s)"
    return f"Fuente de conciliación registrada ({kind}, {role}): {location} [{source_id[:8]}] — leí {found}."


@server.tool(annotations=READ)
async def reconciliation_sources() -> str:
    """List the reconciliation sources registered in the shared flow."""
    conn = await asyncio.to_thread(open_flow)
    try:
        sources = await asyncio.to_thread(flow_store.list_sources, conn, False)
    finally:
        conn.close()
    if not sources:
        return "No hay fuentes de conciliación registradas (usa register_reconciliation_source)."
    return "\n".join(f"• {s['kind']} ({s['role']}): {s['location']} {s['label']} {'(activa)' if s['enabled'] else '(inactiva)'}" for s in sources)


@server.tool(annotations=READ)
async def search_ignite_rag(query: str, limit: int = 5) -> str:
    """Semantic search over Ignite API's RAG (every document Ignite API processed, from Autopilot, Ignite Chat or any client)."""
    try:
        vector = memory.to_pgvector((await memory.embed([query], task_type="RETRIEVAL_QUERY"))[0])
    except (RuntimeError, ValueError, IndexError) as exc:
        raise ToolError(f"No pude preparar la búsqueda (Gemini): {exc}") from exc
    conn = await asyncio.to_thread(open_flow)
    try:
        hits = await asyncio.to_thread(flow_store.search_ignite_chunks, conn, vector, max(1, min(limit, 20)))
    finally:
        conn.close()
    if not hits:
        return "El RAG de Ignite API no tiene documentos todavía."
    return "\n".join(f"• {h['file_name']} ({h['template_used']}, {h['created_at']:%d/%m/%Y}, similitud {h['score']:.2f}): {h['content'][:400]}" for h in hits)


if __name__ == "__main__":
    server.run()
