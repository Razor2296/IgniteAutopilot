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
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import openpyxl
import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from psycopg import sql

from backend.core.attachments import AttachmentError
from backend.core.ignite_rows import normalize_rows
from backend.core.mcp_uploads import proposal_artifact, verify_proposal
from backend.core.module_config import config_json, module_value
from backend.core.schemas import process_reference
from backend.core.settings import DATABASE_URL_ENV, get_settings
from backend.tools import memory
from backend.tools.guardrails import redact, redact_value
from mcp_servers.business import (
    database_server,
    flow_store,
    foundry_reconciliation,
    ignite_client,
    payment_inbox,
    reconciliation,
    reconciliation_mirror,
    usage,
    vision,
)
from mcp_servers.shared.common import confine, server_data_dir, setup_server_logging, workspace_roots

REPORTS_DIR_ENV = "AUTOPILOT_DOCUMENTS_REPORTS"
"""Env var with the folder for reconciliation reports (default ~/Documents/Autopilot/Reportes)."""

INBOX_DIR_ENV = "AUTOPILOT_DOCUMENTS_INBOX"
"""Env var with the documents inbox folder (default ~/Documents/Autopilot/Entrada)."""

logger = setup_server_logging("documents")

RECEIPT_TEXT_TOTAL_PATTERN = re.compile(module_value("documents_server", "receipt_text_total_pattern"))
"""Explicit labelled amount in a plain-text payment receipt."""

READ = ToolAnnotations(read_only_hint=True)
"""Reads files and sends them to the user's own Ignite API / Gemini; changes nothing of the user's."""

REVERSIBLE_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Writes Autopilot's registries and new report files (policy: auto)."""

DOCUMENT_TYPES = module_value("documents_server", "document_types")
"""Document types Autopilot recognizes: Ignite API template ('' = handled without a template) and description."""

TEMPLATE_FIELDS = module_value("documents_server", "template_fields")
"""Field lists used when Gemini extracts a document Ignite API cannot take (e.g. a photo of an invoice)."""

NAME_HINTS = tuple(module_value("documents_server", "name_hints"))
"""File-name keywords used to classify when Gemini is not available."""

SUPPORTED_SUFFIXES = tuple(module_value("documents_server", "supported_suffixes"))
"""Files the inbox and the reconciliation accept."""

IMAGE_SUFFIXES = tuple(module_value("documents_server", "image_suffixes"))
"""Image files."""

TABLE_SUFFIXES = tuple(module_value("documents_server", "table_suffixes"))
"""Spreadsheets read locally as payment tables."""

INBOX_BATCH = module_value("documents_server", "inbox_batch")
"""Files processed per inbox run (keeps each run under the tool timeout)."""

CONTRACT_MILESTONES = tuple(module_value("documents_server", "contract_milestones"))
"""Days before an end or notice date at which a contract alert is sent (once each)."""

TEMPLATE_KINDS = module_value("documents_server", "template_kinds")
"""Document kind of an Ignite API extraction made by another client (by its template)."""

REJECT_LABELS = module_value("documents_server", "reject_labels")
"""Readable reject reasons (English tool output; the model answers in the user's language)."""

EXTERNAL_BATCH = module_value("documents_server", "external_batch")
"""Ignite API extractions from other clients adopted per run."""

SOURCE_ROW_LIMIT = module_value("documents_server", "source_row_limit")
"""Rows read from a database reconciliation source."""

BLOB_EVENT_WAIT_SECONDS = module_value("documents_server", "blob_event_wait_seconds")
"""Maximum time a desktop reconciliation waits for asynchronous Blob/Event Grid extraction."""

BLOB_EVENT_POLL_SECONDS = module_value("documents_server", "blob_event_poll_seconds")
"""Interval between checks for asynchronous Blob/Event Grid extraction completion."""

SQL_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
"""Plain SQL identifier (SQLite table names cannot be bound as parameters)."""

FLOW_LEASE = module_value("documents_server", "flow_lease")
"""Neon lease that keeps one payment-flow writer at a time across the desktop and the cloud nodes."""

FLOW_LEASE_MARGIN_SECONDS = module_value("documents_server", "flow_lease_margin_seconds")
"""Lease time added to the longest tool call, so a pass never outlives its lease."""

LOCAL_SOURCE_PREFIXES = ("sqlserver:", "sqlite:")
"""Database sources that live on the user's PC (Neon sources are reachable from every node)."""

REPORT_LANGUAGES = tuple(module_value("documents_server", "report_languages"))
"""Languages the reconciliation result has texts for (the default comes from AUTOPILOT_REPORT_LANGUAGE)."""



def report_texts(texts: dict[str, dict[str, Any]], tolerance: float | None = None,
                 days_window: int | None = None) -> dict[str, dict[str, Any]]:
    """Format the workbook criteria with the dbt defaults and request overrides."""
    defaults = reconciliation.DBT_RULES
    scores = {
        "tolerance": defaults["tolerancia_monto"] if tolerance is None else tolerance,
        "relative_tolerance": defaults["tolerancia_relativa_flujo"] * 100,
        "days_before": defaults["ventana_dias_antes"],
        "days_after": defaults["ventana_dias_despues"] if days_window is None else days_window,
        "score_amount": reconciliation.SCORE_AMOUNT, "score_reference": reconciliation.SCORE_REFERENCE,
        "score_party": reconciliation.SCORE_PARTY, "score_date": reconciliation.SCORE_DATE, "penalty_date": reconciliation.PENALTY_DATE,
        "match_threshold": reconciliation.MATCH_THRESHOLD, "match_threshold_below": reconciliation.MATCH_THRESHOLD - 1,
        "review_threshold": reconciliation.REVIEW_THRESHOLD, "high_confidence": reconciliation.HIGH_CONFIDENCE,
    }
    for text in texts.values():
        text["rules"] = [[label.format(**scores), value.format(**scores)] for label, value in text["rules"]]
    return texts


REPORT_TEXT: dict[str, dict[str, Any]] = report_texts(config_json("reports/reconciliation.json"))
"""Every text of the reconciliation result (Excel workbook, summary, Neon run summary) in English and Spanish."""

REPORT_THEME = module_value("documents_server", "report_theme")
"""Configured colors, number formats and layout rules for reconciliation workbooks."""

DIRECTION_WORDS = module_value("documents_server", "direction_words")
"""Payment directions (stored in Spanish by the parsers) as English words."""

_flow_schema_ready = False
"""True once the shared schema was ensured in this server process."""

_flow_lock = asyncio.Lock()
_manual_reconciliation_lock = asyncio.Lock()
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
    """Replace a registry only after its new JSON has been written."""
    target = data_folder() / name
    pending = target.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        pending.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        pending.replace(target)
    except OSError as exc:
        try:
            pending.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.warning("Could not remove pending registry %s: %s", pending.name, cleanup_error)
        raise ToolError(f"No pude guardar {name}: {exc}") from exc


def load_ledger() -> dict[str, Any]:
    """Return the documents ledger."""
    return _load("ledger.json", "documents")


def save_ledger(ledger: dict[str, Any]) -> None:
    """Merge changed entries and metadata into the current on-disk ledger."""
    current = load_ledger()
    current["documents"].update(ledger.get("documents", {}))
    current.update({key: value for key, value in ledger.items() if key != "documents"})
    _save("ledger.json", current)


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


async def extract_rows(path: Path, template: str) -> tuple[list[dict[str, Any]], str, str | None]:
    """Extract rows with Ignite API first, retaining its failure if Gemini also fails."""
    fallback_available = vision.available() and template in TEMPLATE_FIELDS
    ignite_failure = "Ignite API returned no extracted rows."
    try:
        response = await ignite_client.extract(path, template)
        rows = normalize_rows(response.get("extracted_info"))
        if rows:
            extraction_id = response.get("ignite_extraction_id") or response.get("extraction_id")
            if extraction_id:
                try:
                    return rows, "ignite", str(uuid.UUID(str(extraction_id)))
                except ValueError:
                    logger.warning("Ignite returned an invalid extraction ID for %s", path.name)
            return rows, "ignite", None
        logger.warning("Ignite API returned no rows for %s", path.name)
    except ToolError as exc:
        if not fallback_available:
            raise
        ignite_failure = str(exc)
        logger.warning("Ignite API failed for %s (%s); using Gemini", path.name, exc)
    if fallback_available:
        prompt = f"Extrae del documento un JSON {{\"rows\": [...]}} con estos campos por fila: {TEMPLATE_FIELDS[template]}. Usa \"\" si falta."
        try:
            answer = await vision.generate_json(path, prompt, step="extract")
        except ToolError as exc:
            raise ToolError(f"{path.name}: {ignite_failure} Gemini fallback: {exc}") from exc
        rows = [row for row in answer.get("rows") or [] if isinstance(row, dict)]
        if rows:
            return rows, "gemini", None
        raise ToolError(f"{path.name}: {ignite_failure} Gemini fallback returned no extracted rows.")
    raise ToolError(f"{path.name}: {ignite_failure}")


def fill_receipt_text_total(path: Path, entry: dict[str, Any]) -> bool:
    """Recover a missing receipt amount from a single unambiguous label in its original text."""
    rows = entry.get("rows") or []
    if path.suffix.lower() != ".txt" or entry.get("type") != "comprobante_pago" or len(rows) != 1:
        return False
    if reconciliation.clean(rows[0].get("Monto_Total")):
        return False
    try:
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        logger.warning("Could not read text receipt %s (%s)", path.name, type(exc).__name__)
        return False
    matches = RECEIPT_TEXT_TOTAL_PATTERN.findall(content)
    if len(matches) != 1 or not reconciliation.parse_amount(matches[0]):
        return False
    rows[0]["Monto_Total"] = matches[0]
    logger.info("Recovered the labelled receipt amount from %s", path.name)
    return True


async def process_file(path: Path, doc_type: str = "auto", ledger: dict[str, Any] | None = None,
                       refresh: bool = False, *, persist: bool = True, cached_only: bool = False) -> dict[str, Any]:
    """Classify, extract and record one file, reusing its cached entry unless refreshed."""
    ledger = ledger if ledger is not None else load_ledger()
    sha = file_hash(path)
    cached = ledger["documents"].get(sha)
    if not refresh and cached and (not cached.get("template") or cached.get("rows")) and doc_type in ("auto", cached.get("type")):
        if fill_receipt_text_total(path, cached) and persist:
            save_ledger({"documents": {sha: cached}})
        return {**cached, "extraction_source": "local_ledger_cache"} if cached_only else cached
    if cached_only and doc_type == "factura":
        try:
            shared = await asyncio.to_thread(flow_store.cached_invoice, sha)
        except (psycopg.Error, RuntimeError) as exc:
            logger.warning("Shared cached invoice lookup failed (%s)", type(exc).__name__)
            shared = None
        if shared and shared["rows"]:
            return {"sha": sha, "name": path.name, "path": str(path), "type": doc_type,
                    "template": DOCUMENT_TYPES[doc_type][0], "via": "ignite", "rows": shared["rows"],
                    "extraction_source": shared["source"], "document_id": shared.get("document_id"),
                    "autopilot_extraction_id": shared.get("autopilot_extraction_id"),
                    "ignite_extraction_id": shared.get("ignite_extraction_id")}
    if cached_only and doc_type != "pagos_excel":
        raise ToolError(f"Test input {path.name} has no cached extraction. Test runs cannot upload to the shared Ignite API.")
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
        entry["rows"], entry["via"], entry["ignite_extraction_id"] = await extract_rows(path, template)
        entry["summary"] = f"{len(entry['rows'])} fila(s) extraídas con {template}"
    elif kind == "contrato":
        entry["contract"] = await vision.extract_contract(path) if vision.available() else {}
        entry["via"] = "gemini"
        entry["summary"] = "contrato analizado"
    elif kind == "imagen" and vision.available():
        prompt = "Describe en español qué hay en la imagen, lista objetos y personas visibles y transcribe cualquier texto. Máximo 8 líneas."
        entry["summary"] = (await vision.generate(path, prompt, step="describe"))[:1500]
        entry["via"] = "gemini"
    fill_receipt_text_total(path, entry)
    if persist:
        save_ledger({"documents": {sha: entry}})
    ledger["documents"][sha] = entry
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


def ledger_invoices(entries: list[dict[str, Any]], unreadable: list[str] | None = None) -> list[reconciliation.Invoice]:
    """Invoices from ledger entries."""
    sources = [entry for entry in entries if entry.get("type") == "factura"]
    resolved = reconciliation.invoices_from_extractions([
        (entry.get("rows") or [], entry["name"], entry.get("template") == "Invoice_Standard") for entry in sources
    ])
    for entry, invoice in zip(sources, resolved, strict=True):
        if invoice:
            invoice.document_sha = entry.get("sha", "")
        elif unreadable is not None:
            unreadable.append(entry["name"])
    return [invoice for invoice in resolved if invoice is not None]


def ledger_payments(entries: list[dict[str, Any]]) -> list[reconciliation.Payment]:
    """Payments from ledger entries (statements, receipts and payment spreadsheets)."""
    payments: list[reconciliation.Payment] = []
    for entry in entries:
        if entry.get("type") not in ("estado_cuenta", "comprobante_pago", "pagos_excel"):
            continue
        try:
            payments.extend(_document_payments(
                entry.get("type"), entry.get("rows") or [], entry["name"], entry.get("sha", ""), entry.get("table") or [],
            ))
        except ValueError as exc:
            logger.warning("Payments not read from %s: %s", entry.get("name"), exc)
    return payments


def _document_payments(kind: str | None, rows: list[dict[str, Any]], label: str, sha256: str,
                       table: list[list[Any]] | None = None) -> list[reconciliation.Payment]:
    """Parse payment evidence and preserve its identity across both document flows.

    Raises:
        ValueError: The spreadsheet does not have a usable amount column.
    """
    if kind == "estado_cuenta":
        payments = reconciliation.payments_from_statement(rows, label)
    elif kind == "comprobante_pago":
        payments = reconciliation.payments_from_receipt(rows, label)
    elif kind == "pagos_excel":
        payments = reconciliation.payments_from_table(table if table is not None else [row.get("_row", []) for row in rows], label)
    else:
        return []
    fingerprint_payments(payments, sha256, single_receipt=kind == "comprobante_pago")
    return payments


def fingerprint_payments(payments: list[reconciliation.Payment], sha256: str, *, single_receipt: bool = False) -> None:
    """Use the file and movement position when a transaction has incomplete identity fields."""
    if not sha256:
        return
    for index, payment in enumerate(payments):
        payment.document_sha = sha256 if single_receipt and len(payments) == 1 else f"{sha256}:{index}"


def _fmt_date(value: date | None) -> str:
    """DD/MM/YYYY or ''."""
    return value.strftime("%d/%m/%Y") if value else ""


async def check_reconciliation_models(language: str) -> None:
    """Check the shared contract before extracting invoices.

    Raises:
        ToolError: The shared rules are missing or incompatible.
    """
    try:
        await asyncio.to_thread(reconciliation._execute_dbt, "check", {})
    except (RuntimeError, psycopg.Error) as exc:
        message = (
            "No se pudieron verificar las reglas de Neon. Comprueba la conexión, el despliegue dbt y la versión del MCP."
            if report_language(language) == "es" else
            "Cannot verify Neon rules. Check the connection, dbt deployment and MCP version."
        )
        raise ToolError(f"{message} ({type(exc).__name__})\nAUTOPILOT_DBT_UNAVAILABLE=true") from exc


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
                 language: str = "", foundry_result: dict[str, Any] | None = None, *,
                 tolerance: float | None = None, days_window: int | None = None) -> Path:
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
    if result.get("unusable"):
        sheets[names["needs_data"]] = (text["needs_data_header"],
                                        [[item["file_name"], item["doc_kind"], item["reason"]] for item in result["unusable"]])
    rules = text["rules"]
    if tolerance is not None or days_window is not None:
        rules = report_texts(config_json("reports/reconciliation.json"), tolerance, days_window)[lang]["rules"]
    sheets[names["rules"]] = (text["rules_header"], rules)
    if validation is not None:
        validated, missing = validation
        sheets[names["validation"]] = (
            text["validation"],
            [[text["confirmed"], v["extracted"].number, v["extracted"].total, v["extracted"].source, v["registered"].number, v["registered"].total,
              v["registered"].issuer, say_all(lang, v["reasons"])] for v in validated]
            + [[text["not_registered"], i.number, i.total, i.source, "", "", i.issuer, text["not_in_system"]] for i in missing],
        )
    recommendations = (foundry_result or {}).get("recommendations", [])
    if recommendations:
        foundry_rows = []
        advisory_items = foundry_reconciliation.outcome_items(result)
        contexts = (foundry_result or {}).get("neon_context", {})
        for recommendation in recommendations:
            item = advisory_items.get(recommendation.get("case_id"))
            if not item:
                continue
            invoice, payment = item.get("invoice"), item.get("payment")
            context = contexts.get(recommendation["case_id"], {})
            cited = set(recommendation.get("history_refs", []))
            history = "; ".join(
                text["foundry_history_entry"].format(
                    ref=record["ref"], date=record["date"], outcome=say(lang, record["outcome"]),
                    superseded=text["foundry_history_superseded"] if record["superseded"] else "",
                )
                for record in context.get("history", []) if record["ref"] in cited
            )
            if not history:
                history = text["foundry_history_labels"].get(context.get("status"), "")
            foundry_rows.append([
                say(lang, item["outcome"]), invoice.number if invoice else "", invoice.total if invoice else "",
                payment.reference if payment else "", payment.amount if payment else "",
                recommendation["recommendation"], recommendation["confidence"],
                ", ".join(recommendation.get("evidence", [])), ", ".join(recommendation.get("concerns", [])),
                recommendation.get("explanation", ""),
                recommendation.get("next_step", ""), history,
            ])
        if foundry_rows:
            sheets[names["foundry"]] = (text["foundry_headers"], foundry_rows)
    book.remove(book.active)
    overview = book.create_sheet(names["summary"])
    overview.append([names["summary"], ""])
    overview.merge_cells("A1:B1")
    overview.append([text["summary"].format(
        matched=len(result["matched"]), review=len(result["review"]), pending=len(result["pending"]),
        unidentified=len(result["unidentified"]), bank=len(result.get("bank_charges", [])),
    ), ""])
    overview.merge_cells("A2:B2")
    overview.append(text["summary_metric_headers"])
    metrics = [
        (names["matched"], len(result["matched"])),
        (names["review"], len(result["review"])),
        (names["pending"], len(result["pending"])),
        (names["unidentified"], len(result["unidentified"])),
        (names.get("needs_data", text["needs_data_header"][0]), len(result.get("unusable", []))),
        (names.get("bank_charges", text["payments"][0]), len(result.get("bank_charges", []))),
    ]
    if result.get("already_settled"):
        metrics.append((text["already_settled_label"], len(result["already_settled"])))
    for metric in metrics:
        overview.append(list(metric))
    foundry_status = (foundry_result or {}).get("status", "not_applicable")
    foundry_message = text["foundry_status"].get(foundry_status, text["foundry_status"]["error"]).format(
        agent=(foundry_result or {}).get("agent", ""),
    )
    overview.append([text["foundry_status_label"], foundry_message])
    for title, (header, rows) in sheets.items():
        sheet = book.create_sheet(title)
        sheet.append(header)
        for row in rows:
            sheet.append(row)
            for cell in sheet[sheet.max_row]:
                if cell.data_type == "f":
                    cell.data_type = "s"
    for sheet in book.worksheets:
        sheet.sheet_view.showGridLines = False
        summary_sheet = sheet.title == names["summary"]
        header_row = 3 if summary_sheet else 1
        for row in sheet.iter_rows():
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if cell.row == 1:
                    cell.fill = PatternFill("solid", fgColor=REPORT_THEME["header_fill"])
                    cell.font = Font(bold=True, color=REPORT_THEME["header_font"], size=15 if summary_sheet else 11)
                    cell.alignment = Alignment(vertical="center", wrap_text=True)
                elif cell.row == header_row:
                    cell.fill = PatternFill("solid", fgColor=REPORT_THEME["accent_fill"])
                    cell.font = Font(bold=True, color=REPORT_THEME["header_fill"])
                elif cell.row > header_row and cell.row % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor=REPORT_THEME["alternate_fill"])
                cell.border = Border(bottom=Side(style="thin", color=REPORT_THEME["border_color"]))
        sheet.row_dimensions[1].height = REPORT_THEME["header_height"]
        for row_index in range(2, sheet.max_row + 1):
            sheet.row_dimensions[row_index].height = REPORT_THEME["body_height"]
        if summary_sheet:
            sheet.row_dimensions[2].height = REPORT_THEME["header_height"]
            sheet.freeze_panes = "A4"
        if not summary_sheet:
            sheet.freeze_panes = "A2"
            if sheet.max_row > 1 and sheet.max_column > 1:
                sheet.auto_filter.ref = sheet.dimensions
        for column_index, column in enumerate(sheet.columns, start=1):
            cells = list(column)
            lengths = [len(str(cell.value or "")) for cell in cells if cell.value is not None]
            width = max(lengths, default=REPORT_THEME["minimum_column_width"]) + 2
            column_letter = openpyxl.utils.get_column_letter(column_index)
            sheet.column_dimensions[column_letter].width = min(
                max(REPORT_THEME["minimum_column_width"], width), REPORT_THEME["maximum_column_width"],
            )
            header = str(sheet.cell(row=header_row, column=column_index).value or "").casefold()
            for cell in cells[header_row:]:
                if any(token in header for token in REPORT_THEME["amount_header_tokens"]):
                    cell.number_format = REPORT_THEME["amount_format"]
                if any(token in header for token in REPORT_THEME["date_header_tokens"]):
                    cell.number_format = REPORT_THEME["date_format"]
        sheet.sheet_properties.tabColor = REPORT_THEME["summary_tab_color"] if summary_sheet else REPORT_THEME["detail_tab_color"]
    book.active = 0
    created = False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            created = True
            book.save(output)
    except FileExistsError as exc:
        raise ToolError(f"Report {target.name} already exists. Choose a new filename.") from exc
    except OSError as exc:
        if created:
            target.unlink(missing_ok=True)
        raise ToolError(f"No pude guardar el reporte {target.name} (¿está abierto en Excel?): {exc}") from exc
    return target


def summarize(result: dict[str, list[Any]], report: Path, validation: tuple[list[dict[str, Any]], list[Any]] | None = None,
              language: str = "", foundry_status: str = "not_applicable", foundry_agent: str = "") -> str:
    """Short text summary of a reconciliation (with the cross against registered invoices when there was one); English unless 'es'."""
    lang = report_language(language)
    text = REPORT_TEXT[lang]

    def money(value: float, currency: str = "") -> str:
        """Amount with thousands separators."""
        return f"{value:,.2f} {reconciliation.currency_code(currency)}".rstrip()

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
            number=m["invoice"].number or m["invoice"].source, total=money(m["invoice"].total, m["invoice"].currency),
            amount=money(m["payment"].amount, m["payment"].currency),
            date=_fmt_date(m["payment"].paid), confidence=say(lang, m["confidence"]), score=m["score"], reasons=say_all(lang, m["reasons"])))
    for m in result["review"][:10]:
        lines.append(text["review_line"].format(
            number=m["invoice"].number or m["invoice"].source, total=money(m["invoice"].total, m["invoice"].currency),
            amount=money(m["payment"].amount, m["payment"].currency),
            date=_fmt_date(m["payment"].paid), score=m["score"], reasons=say_all(lang, m["reasons"])))
    for i in result["pending"][:10]:
        lines.append(text["pending_line"].format(number=i.number or i.source, issuer=i.issuer, total=money(i.total), currency=i.currency))
    for p in result["unidentified"][:10]:
        lines.append(text["unidentified_line"].format(
            amount=money(p.amount, p.currency), date=_fmt_date(p.paid), reference=p.reference or "—", source=p.source))
    for p in result.get("bank_charges", [])[:10]:
        lines.append(text["bank_line"].format(detail=p.text or p.reference, amount=money(p.amount), date=_fmt_date(p.paid)))
    for i in result.get("no_charge", [])[:10]:
        lines.append(text["no_charge_line"].format(number=i.number or i.source, issuer=i.issuer, currency=i.currency))
    for item in result.get("unusable", [])[:10]:
        lines.append(text["unusable_line"].format(
            file_name=item.get("file_name", ""), doc_kind=item.get("doc_kind", ""), reason=item.get("reason", "")))
    if result.get("unusable"):
        lines.append(text["needs_data_line"].format(count=len(result["unusable"])))
    if result.get("already_settled"):
        lines.append(text["already_settled"].format(count=len(result["already_settled"])))
    lines.append(text["foundry_status"].get(foundry_status, text["foundry_status"]["error"]).format(agent=foundry_agent))
    return "\n".join(lines)


def decision_items(rows: list[dict]) -> list[dict]:
    """Keep only business fields. Never put paths, prompts or tool output in a decision notice."""
    keys = ("outcome", "foundry", "needs_attention", "invoice_number", "invoice_total", "currency", "payment_amount", "payment_date", "payment_reference")
    return [{key: item[key] for key in keys if key in item} for item in rows if isinstance(item, dict)]


def decision_event(state: str, language: str, invoices: list[dict], *, run_id: str, started_at: datetime | str | None = None,
                   review: bool = False, report: str = "", batch_id: str = "", case_id: str = "", report_sha256: str = "",
                   operational: bool = False, mirrored: bool | None = None, publish_id: str = "",
                   mirror_copy: tuple[str, str] | None = None) -> str:
    """Append a single machine-readable event only after a new owner state was saved."""
    numbers = list(dict.fromkeys(str(item["invoice_number"]) for item in invoices if item.get("invoice_number")))
    return "\nAUTOPILOT_DECISION_EVENT=" + json.dumps({
        "state": state, "language": report_language(language), "invoices": numbers,
        "process_hash": process_reference(run_id), "started_at": started_at, "batch_id": batch_id,
        "case_id": case_id, "run_id": run_id, "report_sha256": report_sha256,
        "review": review, "report": report, "operational": operational, "items": decision_items(invoices),
        "mirrored": mirrored, "publish_id": publish_id,
        "mirror_copy": mirror_copy,
    }, default=str)


def advisory_review_notice(run_id: str, reviews: dict[str, Any], language: str) -> str:
    """Make a short review request for the operator and the notification renderer."""
    if not reviews:
        return ""
    lang = report_language(language)
    case_id, case = next(iter(reviews.items()))
    suggestion = case["suggestion"]
    detail = suggestion.get("next_step") or suggestion.get("explanation") or suggestion["recommendation"]
    why = say_all(lang, case["dbt_reasons"]) or say(lang, case["dbt_outcome"])
    message = REPORT_TEXT[lang]["foundry_review_notice"].format(
        count=len(reviews), run_id=run_id, case_id=case_id, invoice=case["invoice_number"] or "—",
        outcome=say(lang, case["dbt_outcome"]), reasons=why, suggestion=detail,
        explanation=suggestion.get("explanation") or "—",
    )
    return ("\nAUTOPILOT_REVIEW_REQUEST=" + " ".join(message.split())
            + decision_event("pending", language, list(reviews.values()), review=True, run_id=run_id))


async def review_with_retry(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Retry a transient advisory failure once without repeating matching or settlement."""
    result = await asyncio.to_thread(foundry_reconciliation.review_candidates, cases)
    if result.get("status") == "error" and result.get("error") in (
        "APIConnectionError", "APITimeoutError", "InternalServerError", "ServiceRequestError", "ServiceResponseError",
    ):
        logger.warning("Retrying transient Foundry review failure (%s)", result["error"])
        return await asyncio.to_thread(foundry_reconciliation.review_candidates, cases)
    return result


def reconciliation_notice(language: str, foundry_status: str, run_id: str, mirrored: bool) -> str:
    """Flag missing downstream confirmations after Excel export, separately from match outcomes."""
    text = REPORT_TEXT[report_language(language)]
    missing = {}
    if foundry_status not in ("completed", "not_applicable"):
        missing["foundry"] = text["step_foundry"]
    if not run_id:
        missing["neon"] = text["step_neon"]
    if not mirrored:
        missing["azure"] = text["step_azure"]
    if not missing:
        return ""
    notice = text["partial_run"].format(steps=", ".join(missing.values()))
    steps = ",".join(missing)
    return f"{notice}\nAUTOPILOT_RECONCILIATION_STATUS=partial\nAUTOPILOT_PENDING_STEPS={steps}\n"


async def run_reconciliation(entries: list[dict[str, Any]], output: Path, tolerance: float | None, days_window: int | None,
                             language: str = "", settled: dict[str, list[str]] | None = None, check_shared: bool = False,
                             *, write_output: bool = True, scope_test_payments: bool = False,
                             ) -> tuple[dict[str, list[Any]], Path, dict[str, Any]]:
    """Reconcile entries, request advice on eligible outcomes and write the final report."""
    unreadable_invoices: list[str] = []
    invoices = reconciliation.dedupe_invoices(await asyncio.to_thread(ledger_invoices, entries, unreadable_invoices))
    payments = reconciliation.dedupe_payments(ledger_payments(entries))
    if scope_test_payments and len(invoices) == 1 and (number := invoices[0].number.strip()):
        number = re.sub(r"\s*-\s*", "-", number)
        reference = re.compile(rf"(?<!\w){re.escape(number)}(?!\w|-\w)", re.IGNORECASE)
        linked = [payment for payment in payments
                  if reference.search(re.sub(r"\s*-\s*", "-", f"{payment.reference} {payment.text}"))]
        if linked:
            payments = linked
    report_text = REPORT_TEXT[report_language(language)]
    unreadable_receipts = [
        {"file_name": entry["name"], "doc_kind": entry["type"], "reason": report_text["unreadable_receipt"]}
        for entry in entries
        if entry.get("type") == "comprobante_pago"
        and not reconciliation.payments_from_receipt(entry.get("rows") or [], entry["name"])
    ]
    if not (invoices or payments or unreadable_receipts):
        raise ToolError("No invoices or payments with readable amounts to reconcile.")
    settled = settled or {}
    settled_invoices, settled_payments = set(settled.get("invoices", [])), set(settled.get("payments", []))
    if check_shared:
        try:
            shared_invoices, shared_payments = await asyncio.to_thread(read_shared_settlements, invoices, payments)
        except psycopg.Error as exc:
            logger.warning("Could not verify shared reconciliation history (%s)", type(exc).__name__)
            raise ToolError(REPORT_TEXT[report_language(language)]["shared_history_unavailable"]) from exc
        settled_invoices.update(shared_invoices)
        settled_payments.update(shared_payments)
    already_settled = [item for item in invoices if reconciliation.invoice_identity(item) in settled_invoices]
    already_paid = [item for item in payments if reconciliation.payment_identity(item) in settled_payments]
    invoices = [invoice for invoice in invoices if reconciliation.invoice_identity(invoice) not in settled_invoices]
    payments = [payment for payment in payments if reconciliation.payment_identity(payment) not in settled_payments]
    try:
        result = await asyncio.to_thread(
            reconciliation.reconcile, invoices, payments, tolerance, days_window,
            bank_charge_words=get_settings().bank_charge_keywords or None,
        )
    except (psycopg.Error, RuntimeError) as exc:
        logger.warning("Could not run the Neon reconciliation rules (%s)", type(exc).__name__)
        raise ToolError("Payment reconciliation could not reach the rules in Neon.") from exc
    result["already_settled"] = already_settled + already_paid
    result["unusable"] = [
        {"file_name": name, "doc_kind": "factura", "reason": report_text["unreadable_invoice"]}
        for name in unreadable_invoices
    ] + unreadable_receipts + incomplete_reconciliation_items(result, language=language)
    cases = foundry_reconciliation.build_outcome_cases(result, {})
    foundry_result = {"status": "not_applicable", "agent": "", "recommendations": []}
    if cases:
        if check_shared and os.getenv(DATABASE_URL_ENV, "").strip():
            await asyncio.to_thread(foundry_reconciliation.attach_neon_history, cases)
        foundry_result = await review_with_retry(cases)
    report = output
    if write_output:
        report = write_report(result, output, language=language, foundry_result=foundry_result,
                              tolerance=tolerance, days_window=days_window)
    return result, report, foundry_result


def read_shared_settlements(invoices: list[reconciliation.Invoice], payments: list[reconciliation.Payment]) -> tuple[set[str], set[str]]:
    """Read confirmed settlement keys without writing local report results to Neon."""
    invoice_keys = [key for invoice in invoices if (key := reconciliation.invoice_identity(invoice))]
    payment_keys = [key for payment in payments if (key := reconciliation.payment_identity(payment))]
    if not (invoice_keys or payment_keys):
        return set(), set()
    with flow_store.connect(read_only=True) as conn:
        settled_invoices, settled_payments = flow_store.matched_identities(conn, invoice_keys, payment_keys)
        sha256 = {item.document_sha for item in [*invoices, *payments] if item.document_sha}
        settled_files = flow_store.matched_file_hashes(conn, sorted(sha256))
    settled_invoices.update(reconciliation.invoice_identity(item) for item in invoices if item.document_sha in settled_files)
    settled_payments.update(reconciliation.payment_identity(item) for item in payments if item.document_sha in settled_files)
    return settled_invoices, settled_payments


def default_report(language: str = "") -> Path:
    """Path of a new timestamped reconciliation report in the reports folder."""
    name = REPORT_TEXT[report_language(language)]["file"]
    return autopilot_folder(REPORTS_DIR_ENV, "Reportes") / f"{name}_{datetime.now():%Y%m%d_%H%M%S_%f}.xlsx"


@server.tool(annotations=READ)
def document_types() -> str:
    """List the document types Autopilot recognizes and the Ignite API template used for each."""
    lines = [f"{key}: {description}" + (f" → Ignite API {template}" if template else "") for key, (template, description) in DOCUMENT_TYPES.items()]
    return "\n".join(lines) + f"\nBandeja automática: {autopilot_folder(INBOX_DIR_ENV, 'Entrada')}"


@server.tool(annotations=READ)
async def extract_document(path: str, doc_type: str = "auto", refresh: bool = False) -> str:
    """Return extracted fields and the Ignite extraction ID when available. Refresh bypasses the local cache."""
    target = confine(path)
    if not target.is_file():
        raise ToolError(f"No existe {target}.")
    entry = await process_file(target, doc_type, refresh=refresh)
    if entry["type"] == "pagos_excel":
        return f"{target.name}: hoja de pagos con {len(entry.get('table') or [])} filas."
    if entry.get("contract"):
        return f"{target.name} (contrato):\n" + json.dumps(entry["contract"], ensure_ascii=False, indent=1)
    if entry["type"] == "imagen":
        return f"{target.name} (imagen): {entry['summary']}"
    extraction_id = entry.get("ignite_extraction_id")
    reference = f"\nIgnite extraction ID: {extraction_id}" if extraction_id else ""
    return f"{target.name} → {entry['type']} ({entry['via']}):{reference}\n" + rows_text(entry.get("rows") or [])


def record_foundry_outcomes(rows: list[dict[str, Any]], foundry: dict[str, Any]) -> None:
    """Attach bounded advisory evidence in original case order before filtering a targeted run."""
    advice = {item["case_id"]: item for item in foundry.get("recommendations", [])}
    counts: dict[str, int] = {}
    for row in rows:
        outcome = row["outcome"]
        if outcome not in ("review", "pending", "unidentified", "matched"):
            continue
        counts[outcome] = counts.get(outcome, 0) + 1
        case_id = f"{outcome}-{counts[outcome]}"
        item = advice.get(case_id)
        status = foundry.get("status", "error")
        evidence = {"case_id": case_id, "agent": foundry.get("agent", ""),
                    "status": "not_selected" if status == "completed" and not item else status}
        if item:
            evidence.update({key: item[key] for key in ("recommendation", "confidence") if key in item})
        row.get("details", row)["foundry"] = evidence


def reconciliation_test_outcomes(result: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Serialize business outcomes without uploading extracted text or local paths."""
    outcomes = []
    for category, outcome in (
        ("matched", "matched"), ("review", "review"), ("pending", "pending"),
        ("unidentified", "unidentified"), ("bank_charges", "bank_charge"),
        ("no_charge", "no_charge"), ("unusable", "unusable"), ("not_in_registry", "not_in_registry"),
    ):
        for item in result.get(category, []):
            row = {"outcome": outcome}
            invoice = item if isinstance(item, reconciliation.Invoice) else None
            payment = item if isinstance(item, reconciliation.Payment) else None
            if isinstance(item, dict):
                invoice, payment = item.get("invoice"), item.get("payment")
                row.update({key: item[key] for key in ("score", "reasons", "file_name", "doc_kind", "reason", "needs_attention") if key in item})
            if invoice is not None:
                invoice_number = re.sub(r"\s*-\s*", "-", invoice.number) if re.fullmatch(
                    r"[A-Za-z][A-Za-z0-9]*(?:\s*-\s*[A-Za-z0-9]+)+", invoice.number,
                ) else invoice.number
                row.update(invoice_number=invoice_number, invoice_total=invoice.total if invoice.amounts else None, invoice_date=invoice.issued,
                           currency=invoice.currency, invoice_sha256=invoice.document_sha)
            if payment is not None:
                row.setdefault("currency", payment.currency)
                row.update(payment_amount=payment.amount, payment_date=payment.paid,
                           payment_reference=payment.reference, payment_sha256=payment.document_sha)
            safe_row = redact_value(row)
            if invoice is not None and re.fullmatch(r"[a-f0-9]{64}", invoice.document_sha):
                safe_row["invoice_sha256"] = invoice.document_sha
            outcomes.append(safe_row)
    return outcomes


def test_proposal_reply(language: str, run_id: str, counts: dict[str, Any]) -> str:
    """Ask the owner to approve a proposal without releasing the workbook or the dashboard."""
    text = REPORT_TEXT[report_language(language)]
    summary = text["summary"].format(
        matched=counts.get("matched") or 0, review=counts.get("review") or 0,
        pending=counts.get("pending") or 0, unidentified=counts.get("unidentified") or 0, bank="—",
    )
    return (f"{summary}\n{text['test_awaiting_approval']}\n"
            f"AUTOPILOT_AWAITING_APPROVAL=true\nAUTOPILOT_RECONCILIATION_ID={run_id}"
            f"\nAUTOPILOT_APPROVAL_CALL={counts.get('approval_call') or run_id}")


def mirror_reconciliation_test(run_id: str, *, diagnose: bool = False, language: str = "") -> bool:
    """Publish a recorded test and preserve its pending flag when Azure SQL is unavailable."""
    text = REPORT_TEXT[report_language(language)]
    if not reconciliation_mirror.enabled():
        if diagnose:
            logger.warning("Azure SQL reporting disabled for test %s", run_id)
            raise ToolError(text["sync_unavailable"])
        return False
    if not reconciliation_mirror.publishes_locally():
        if diagnose:
            logger.warning("Azure SQL publication for test %s must run on the cloud node", run_id)
            raise ToolError(text["sync_use_cloud"])
        return False
    try:
        with flow_store.connect() as conn:
            if diagnose:
                rows = flow_store.reconciliation_history(conn, run_id, 1)
                if not rows or not rows[0]["is_test"]:
                    raise ToolError(text["sync_not_test"])
                if rows[0]["status"] != "done" or not rows[0]["report_ready"]:
                    raise ToolError(reconciliation_message(rows[0], language))
            reconciliation_mirror.publish_invoice_extractions(conn, run_id)
            return reconciliation_mirror.publish_test_run(conn, run_id)
    except ToolError:
        raise
    except (*reconciliation_mirror.MIRROR_ERRORS, OSError, RuntimeError, ValueError) as exc:
        logger.warning(*reconciliation_mirror.publication_failure_log("refresh_test_extractions", exc, run_id))
        if diagnose and isinstance(exc, reconciliation_mirror.MirrorConfigurationError):
            raise ToolError(text["sync_unavailable"]) from exc
        return False


def publish_pending_mirrors(run_id: str | None = None) -> set[str]:
    """Publish one operational run from the cloud node; surface sync failures to the MCP tool."""
    if not reconciliation_mirror.publishes_locally():
        return set()
    with flow_store.connect() as conn:
        confirmed = reconciliation_mirror.publish_pending(conn, run_id=run_id, raise_on_error=True)
        if not confirmed and run_id:
            rows = flow_store.reconciliation_history(conn, run_id, 1)
            if rows and not rows[0]["is_test"] and rows[0]["status"] == "done" and rows[0]["report_ready"]:
                if rows[0]["azure_mirror_pending"] is False:
                    return {run_id}
                raise RuntimeError("Dashboard update is still pending")
        return confirmed


async def reconcile_payment_test(label: str, invoices: list[str], payments: list[str], output_path: str, tolerance: float | None,
                                 days_window: int | None, language: str, refresh_extractions: bool, request_id: str = "") -> str:
    """Run a file-scoped test. Neon stores the proposal until the owner approves the Excel report and dashboard update."""
    if not invoices or not payments:
        raise ToolError("Provide explicit invoice and payment inputs for a reconciliation test.")
    try:
        run_id = str(uuid.UUID(request_id)) if request_id else str(uuid.uuid4())
    except ValueError as exc:
        raise ToolError("Provide a valid UUID for the test request ID.") from exc
    invoice_paths, payment_paths = expand_paths(invoices), expand_paths(payments)
    if not invoice_paths or not payment_paths:
        raise ToolError("The test requires supported files on both input lists.")
    manifest = [[file_hash(path) for path in paths] for paths in (invoice_paths, payment_paths)]
    defaults = reconciliation.DBT_RULES
    parameters = [tolerance if tolerance is not None else defaults["tolerancia_monto"],
                  days_window if days_window is not None else defaults["ventana_dias_despues"]]
    fingerprint = hashlib.sha256(json.dumps([label, manifest, *parameters, refresh_extractions]).encode()).hexdigest()
    text = REPORT_TEXT[report_language(language)]
    reference = text["sync_reference"].format(run_id=run_id)
    try:
        recorded = await asyncio.to_thread(flow_store.start_reconciliation_test, run_id, redact(label)[0],
                                           [redact(path.name)[0] for path in payment_paths], fingerprint)
    except (psycopg.Error, RuntimeError) as exc:
        logger.error("Cannot register reconciliation test %s in Neon (%s)", run_id, type(exc).__name__)
        raise ToolError(text["test_start_error"]) from exc
    if recorded and recorded.get("owner_decision") == "reject":
        return text["test_rejected"]
    if recorded and recorded.get("awaiting_owner") == "true":
        reconciliation_mirror.start_warmup()
        return test_proposal_reply(language, run_id, recorded)
    if recorded and recorded["status"] == "done":
        if not recorded["report_ready"]:
            raise ToolError(f"{text['status_no_excel']} {reference}")
        reconciliation_mirror.start_warmup()
        await reconciliation_mirror.wait_for_warmup()
        mirrored = await asyncio.to_thread(mirror_reconciliation_test, run_id)
        counts = text["summary"].format(**recorded, bank="—")
        return (f"{counts}\n{text['test_recorded'].format(run_id=run_id)}\n"
                f"{text['test_mirrored' if mirrored else 'test_mirror_pending']}\n"
                f"AUTOPILOT_AZURE_MIRROR={'confirmed' if mirrored else 'pending'}\nAUTOPILOT_RECONCILIATION_ID={run_id}")
    try:
        await check_reconciliation_models(language)
        ledger = load_ledger()
        if refresh_extractions:
            raise ToolError("Test runs use cached extractions and cannot refresh documents through the shared Ignite API.")
        reconciliation_mirror.start_warmup()
        entries = []
        for path in invoice_paths:
            entries.append(await process_file(path, "factura", ledger, persist=False, cached_only=True))
        for path in payment_paths:
            kind = "pagos_excel" if path.suffix.lower() in TABLE_SUFFIXES else "auto"
            entries.append(await process_file(path, kind, ledger, persist=False, cached_only=True))
        entries = list({entry["sha"]: entry for entry in entries}.values())
        output = confine(output_path) if output_path else default_report(language)
        result, report, foundry = await run_reconciliation(entries, output, tolerance, days_window, language,
                                                          write_output=False, scope_test_payments=len(invoice_paths) == 1)
        outcomes = reconciliation_test_outcomes(result)
        record_foundry_outcomes(outcomes, foundry)
        invoice_numbers = {row["invoice_sha256"]: row["invoice_number"] for row in outcomes if row.get("invoice_sha256")}
        invoice_inputs = [
            {"sha256": entry["sha"], "invoice_number": invoice_numbers.get(entry["sha"]),
             "source": entry["extraction_source"], "document_id": entry.get("document_id"),
             "autopilot_extraction_id": entry.get("autopilot_extraction_id"),
             "ignite_extraction_id": entry.get("ignite_extraction_id")}
            for entry in entries if entry["type"] == "factura"
        ]
        write_report(result, report, language=language, foundry_result=foundry, tolerance=tolerance, days_window=days_window)
        proposal = summarize(result, report, language=language, foundry_status=foundry["status"], foundry_agent=foundry["agent"])
    except (Exception, asyncio.CancelledError) as exc:
        status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        try:
            await asyncio.to_thread(flow_store.finish_reconciliation_test, run_id, status, [], type(exc).__name__)
        except (psycopg.Error, RuntimeError) as audit_error:
            logger.error("Cannot close reconciliation test %s in Neon (%s)", run_id, type(audit_error).__name__)
            if status != "cancelled":
                raise ToolError(f"{text['test_save_error']} {reference}") from audit_error
        if status == "cancelled":
            raise
        logger.error("Reconciliation test %s failed (%s)", run_id, type(exc).__name__)
        if isinstance(exc, ToolError):
            raise ToolError(f"{exc} {reference}") from exc
        raise ToolError(f"{text['test_failed']} {reference}") from exc
    try:
        artifact = await asyncio.to_thread(proposal_artifact, report)
        approval_call = await asyncio.to_thread(
            flow_store.stage_reconciliation_test, run_id, outcomes, invoice_inputs, str(report), artifact=artifact)
    except (psycopg.Error, RuntimeError, AttachmentError) as exc:
        logger.error("Cannot save reconciliation test results for %s (%s)", run_id, type(exc).__name__)
        raise ToolError(f"{text['test_save_error']} {reference}") from exc
    visible = "\n".join(line for line in proposal.splitlines() if not line.startswith(text["report"].split("{", 1)[0]))
    return (f"{visible}\n{text['test_awaiting_approval']}\nAUTOPILOT_AWAITING_APPROVAL=true\nAUTOPILOT_RECONCILIATION_ID={run_id}"
            + f"\nAUTOPILOT_APPROVAL_CALL={approval_call}" + decision_event(
                "pending", language, outcomes, run_id=run_id, started_at=(recorded or {}).get("started_at")))


@server.tool(annotations=REVERSIBLE_WRITE)
async def publish_reconciliation_mirrors(run_id: str = "", language: str = "") -> str:
    """Publish a Neon result and its pending correction ancestors to Azure SQL. Use es or en.

    Call after a desktop reconciliation left the dashboard pending. Requires run_id and excludes unrelated lots.
    Empty queue and synchronization failure are distinct. Does not repeat matching or change payments.
    """
    text = REPORT_TEXT[report_language(language)]
    if not reconciliation_mirror.publishes_locally():
        raise ToolError(text["sync_use_cloud"])
    if not run_id.strip():
        raise ToolError(text["sync_run_id_required"])
    try:
        target = str(uuid.UUID(run_id.strip()))
    except ValueError as exc:
        raise ToolError(text["sync_invalid"]) from exc
    try:
        confirmed = await asyncio.to_thread(publish_pending_mirrors, target)
    except (*reconciliation_mirror.MIRROR_ERRORS, OSError, RuntimeError, ValueError) as exc:
        logger.warning(*reconciliation_mirror.publication_failure_log("publish_reconciliation_mirrors", exc, target))
        raise ToolError(text["sync_failed"]) from exc
    if not confirmed:
        return text["sync_nothing_pending"]
    return f"{text['sync_publish_ok']}\nAUTOPILOT_AZURE_MIRROR=confirmed"


@server.tool(annotations=REVERSIBLE_WRITE)
async def retry_reconciliation_test_mirror(run_id: str, language: str = "") -> str:
    """Update reporting for a saved test without repeating the reconciliation. Use es or en."""
    text = REPORT_TEXT[report_language(language)]
    try:
        run_id = str(uuid.UUID(run_id))
    except ValueError as exc:
        raise ToolError(text["sync_invalid"]) from exc
    if not await asyncio.to_thread(mirror_reconciliation_test, run_id, diagnose=True, language=language):
        raise ToolError(text["sync_retry_failed"])
    return f"{text['sync_retry_ok']} {text['sync_reference'].format(run_id=run_id)}\nAUTOPILOT_AZURE_MIRROR=confirmed"


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
@reconciliation_mirror.readiness_scope()
async def approve_reconciliation_test(run_id: str, decision: Literal["approve", "reject"], reason: str, call_id: str,
                                      language: str = "", actor: str = "desktop") -> str:
    """Vote on the current test call. Only a different second approver can release its workbook."""
    text = REPORT_TEXT[report_language(language)]
    try:
        run_id = str(uuid.UUID(run_id))
    except ValueError as exc:
        raise ToolError(text["sync_invalid"]) from exc
    reason = reason.strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", actor):
        raise ToolError(text["test_decision_invalid"])
    if decision not in ("approve", "reject") or not reason or len(reason) > foundry_reconciliation.MAX_DECISION_REASON_CHARS:
        raise ToolError(text["test_decision_invalid"])
    try:
        staged = await asyncio.to_thread(flow_store.staged_reconciliation_test, run_id)
    except (psycopg.Error, RuntimeError) as exc:
        logger.warning("Cannot read staged reconciliation test %s (%s)", run_id, type(exc).__name__)
        raise ToolError(text["test_not_waiting"]) from exc
    if not staged or staged.get("approval_call") != call_id:
        raise ToolError(text["test_not_waiting"])
    if decision == "reject":
        try:
            rejected = await asyncio.to_thread(flow_store.reject_staged_reconciliation_test, run_id, redact(reason)[0], actor, call_id)
        except (psycopg.Error, RuntimeError) as exc:
            logger.warning("Cannot reject reconciliation test %s (%s)", run_id, type(exc).__name__)
            raise ToolError(text["test_save_error"]) from exc
        if not rejected:
            raise ToolError(text["test_not_waiting"])
        return text["test_rejected"] + decision_event(
            "rejected", language, staged.get("outcomes") or staged.get("invoice_inputs") or [],
            run_id=run_id, started_at=staged.get("started_at"))
    report_path = str(staged.get("report_path") or "")
    if not report_path:
        raise ToolError(text["status_no_excel"])
    try:
        report = proposal_report_path(report_path, staged.get("artifact") or {})
        report_path = str(report)
        if report.suffix.lower() != ".xlsx":
            raise ToolError(text["status_no_excel"])
        await asyncio.to_thread(verify_proposal, report, staged.get("artifact") or {})
    except (AttachmentError, OSError, ToolError) as exc:
        logger.warning("Cannot verify staged report %s (%s)", run_id, type(exc).__name__)
        raise ToolError(text["status_no_excel"]) from exc
    try:
        stage = await asyncio.to_thread(
            flow_store.finish_reconciliation_test, run_id, "completed", staged.get("outcomes") or [],
            invoice_inputs=staged.get("invoice_inputs") or [], report_path=report_path, actor=actor, reason=redact(reason)[0], call_id=call_id,
        )
        if stage == "confirming":
            return confirmation_reply(run_id, staged, language, practice=True)
    except (psycopg.Error, RuntimeError) as exc:
        logger.error("Cannot release reconciliation test %s (%s)", run_id, type(exc).__name__)
        raise ToolError(text["test_save_error"]) from exc
    reconciliation_mirror.start_warmup()
    await reconciliation_mirror.wait_for_warmup()
    mirrored = await asyncio.to_thread(mirror_reconciliation_test, run_id)
    body = text["test_approved" if mirrored else "test_approved_mirror_pending"]
    return (f"{body}\n{text['report'].format(path=report_path)}\n"
            f"AUTOPILOT_AZURE_MIRROR={'confirmed' if mirrored else 'pending'}\nAUTOPILOT_RECONCILIATION_ID={run_id}"
            + decision_event("approved", language, staged.get("outcomes") or staged.get("invoice_inputs") or [],
                             run_id=run_id, started_at=staged.get("started_at"),
                             report_sha256=(staged.get("artifact") or {}).get("sha256", ""),
                             report=report_path, mirrored=mirrored, publish_id=run_id if not mirrored else "",
                             mirror_copy=(text["test_approved_mirror_pending"], text["test_approved"])))


@server.tool(annotations=REVERSIBLE_WRITE)
@reconciliation_mirror.readiness_scope()
async def reconcile_payments(invoices: list[str] | None = None, payments: list[str] | None = None, output_path: str = "",
                             tolerance: float | None = None, days_window: int | None = None, language: str = "",
                             refresh_extractions: bool = False, test_label: str = "", test_run_id: str = "",
                             initiator: str = "desktop") -> str:
    """Propose invoice matches and prepare a draft Excel workbook. Wait for the owner's decision before publication.

    For operational proposals use decide_reconciliation with the saved run and approval call, only after a human decision.

    `invoices` / `payments` are files or folders (PDF, images, Excel/CSV of payments). When only one
    side is supplied, use previously extracted local documents for the other side. When both are empty,
    use the whole local ledger. Unmatched invoices and payments are listed even when one side is empty.
    Files with identical content are included only once. Confirmed items from earlier manual runs are skipped.
    Set refresh_extractions to submit the supplied source documents to the current extractor instead of using cached rows.
    For every requested test, supply a nonempty test_label and both input lists. A test records its proposal in Neon
    and waits for documents__approve_reconciliation_test before releasing the Excel report and the Azure SQL update.
    It uses cached extractions and local payment tables.
    For a single-invoice test, when payment rows explicitly reference the invoice, evaluate only those rows.
    Use the same test_run_id UUID to resume an identical test request.
    The report and summary are in English; pass language='es' only when the user asks for them in Spanish.
    """
    started_at = datetime.now().astimezone().isoformat()
    async with _manual_reconciliation_lock, flow_store.run_origin(initiator, False):
        if test_run_id and not test_label.strip():
            raise ToolError("Provide a test label to use a test run ID.")
        if test_label.strip():
            return await reconcile_payment_test(test_label.strip(), invoices or [], payments or [], output_path,
                                                tolerance, days_window, language, refresh_extractions, test_run_id)
        await check_reconciliation_models(language)
        ledger = load_ledger()
        reconciliation_mirror.start_warmup()
        if invoices or payments:
            invoice_paths = expand_paths(invoices or [])
            payment_paths = expand_paths(payments or [])
            entries = []
            for path in invoice_paths:
                entries.append(await process_file(path, "factura", ledger, refresh=refresh_extractions))
            for path in payment_paths:
                kind = "pagos_excel" if path.suffix.lower() in TABLE_SUFFIXES else "auto"
                entries.append(await process_file(path, kind, ledger, refresh=refresh_extractions))
            entries = list({entry["sha"]: entry for entry in entries}.values())
            ledger = load_ledger()
            if entries and not (invoices and payments):
                submitted = {entry["sha"] for entry in entries}
                counterpart_types = {"estado_cuenta", "comprobante_pago", "pagos_excel"} if invoices else {"factura"}
                entries.extend(entry for sha, entry in ledger["documents"].items()
                               if sha not in submitted and entry.get("type") in counterpart_types)
        else:
            entries = list(ledger["documents"].values())
        output = confine(output_path) if output_path else default_report(language)
        settled = ledger.setdefault("manual_settlements", {"invoices": [], "payments": []})
        result, report, foundry_result = await run_reconciliation(entries, output, tolerance, days_window, language, settled, check_shared=True)
        summary = summarize(result, report, language=language, foundry_status=foundry_result.get("status", "error"),
                            foundry_agent=foundry_result.get("agent", ""))
        outcomes = reconciliation_test_outcomes(result)
        record_foundry_outcomes(outcomes, foundry_result)
        extraction_ids = {entry["sha"]: str(entry["ignite_extraction_id"]) for entry in entries
                          if entry.get("type") == "factura" and entry.get("sha") and entry.get("ignite_extraction_id")}
        for item in outcomes:
            if extraction_id := extraction_ids.get(item.get("invoice_sha256", "")):
                item["ignite_extraction_id"] = extraction_id
        matches = flow_store.file_reconciliation_matches(outcomes)
        for match, pair in zip(matches[:len(result["matched"])], result["matched"], strict=True):
            match["invoice_identity"] = reconciliation.invoice_identity(pair["invoice"]) or None
            match["payment_identity"] = reconciliation.payment_identity(pair["payment"]) or None
        proposal = await operational_proposal(report, outcomes, language, started_at)
        counts = {key: len(result[key]) for key in ("matched", "review", "pending", "unidentified")}
        run = {**counts, "report_path": str(report), "summary": summary[:4000], "owner_proposal": proposal,
               "foundry_reviews": foundry_reconciliation.review_requests(result, foundry_result)}
        run_id = await asyncio.to_thread(flow_store.stage_manual, run, matches)
        return operational_reply(run_id, proposal, summary)


async def operational_proposal(report: Path, items: list[dict], language: str, started_at: str) -> dict:
    """Bind the owner's one-time decision to the exact workbook and business rows."""
    artifact = await asyncio.to_thread(proposal_artifact, report)
    return {"started_at": started_at, "approval_call": str(uuid.uuid4()), "artifact": artifact, "items": decision_items(items),
            "language": report_language(language)}


def operational_reply(run_id: str, proposal: dict, summary: str) -> str:
    """Present the proposal without publishing the workbook or counting it as settled."""
    language = proposal["language"]
    text = REPORT_TEXT[language]
    visible = "\n".join(line for line in summary.splitlines() if not line.startswith(text["report"].split("{", 1)[0]))
    return (f"{text['live_waiting']}\n{visible}\nAUTOPILOT_AWAITING_APPROVAL=true\nAUTOPILOT_RECONCILIATION_ID={run_id}"
            f"\nAUTOPILOT_APPROVAL_CALL={proposal['approval_call']}"
            + decision_event("pending", language, proposal["items"], operational=True,
                             run_id=run_id, batch_id=proposal.get("batch_id", ""), started_at=proposal.get("started_at")))


def proposal_report_path(path: str, artifact: dict) -> Path:
    """Restore foreign-host workbooks only under this node's private reports directory."""
    folder = autopilot_folder(REPORTS_DIR_ENV, "Reportes").resolve()
    if artifact.get("key") and artifact.get("sha256") and not Path(path).is_absolute():
        key = uuid.UUID(artifact["key"])
        return confine(str(folder / f"Reconciliation_{key}.xlsx"), [folder])
    return confine(path, [*workspace_roots(), folder])


def verify_operational_report(path: str, artifact: dict) -> str:
    """Verify the draft before committing any operational outcomes."""
    report = proposal_report_path(path, artifact)
    if report.suffix.lower() != ".xlsx" or not artifact.get("sha256"):
        raise ToolError("Invalid reconciliation workbook.")
    verify_proposal(report, artifact)
    return str(report)


def confirmation_reply(run_id: str, draft: dict, language: str, *, practice: bool) -> str:
    """Report the first vote without exposing a draft path or releasing a workbook."""
    return (REPORT_TEXT[report_language(language)]["confirmation_needed"]
            + f"\nAUTOPILOT_CONFIRMATION_REQUIRED=true\nAUTOPILOT_RECONCILIATION_ID={run_id}"
            + decision_event("confirming", language, draft.get("outcomes" if practice else "items") or [],
                             operational=not practice, run_id=run_id, batch_id=draft.get("batch_id", ""),
                             started_at=draft.get("started_at")))


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
async def decide_reconciliation(run_id: str, call_id: str, decision: Literal["approve", "reject"],
                                reason: str, actor: str = "desktop") -> str:
    """Cast one authenticated vote. Only the second eligible approval releases the saved proposal."""
    run_id, call_id = str(uuid.UUID(run_id)), str(uuid.UUID(call_id))
    if decision not in ("approve", "reject") or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", actor):
        raise ToolError("Invalid decision.")
    approved = decision == "approve"
    reason = redact(reason)[0]
    if not reason.strip() or len(reason) > foundry_reconciliation.MAX_DECISION_REASON_CHARS:
        raise ToolError("A decision reason is required.")
    async with _manual_reconciliation_lock:
        conn = await asyncio.to_thread(open_flow)
        try:
            proposal = await asyncio.to_thread(flow_store.decide_operational, conn, run_id, call_id, approved,
                                               actor, reason, verify_operational_report)
            if proposal.get("confirming"):
                return confirmation_reply(run_id, proposal, proposal["language"], practice=False)
            path = proposal["run"]["report_path"]
        except (RuntimeError, psycopg.Error) as exc:
            logger.warning("Payment decision refused (%s)", type(exc).__name__)
            raise ToolError("Refresh the proposal and use an eligible approver at the same level.") from exc
        finally:
            conn.close()
    language = proposal["language"]
    text = REPORT_TEXT[language]
    mirrored = False
    if approved and reconciliation_mirror.publishes_locally():
        try:
            mirrored = run_id in await asyncio.to_thread(publish_pending_mirrors, run_id)
        except (*reconciliation_mirror.MIRROR_ERRORS, OSError, RuntimeError, ToolError) as exc:
            logger.warning(*reconciliation_mirror.publication_failure_log("approved_run", exc, run_id))
    state = "approved" if approved else "rejected"
    message = text["live_" + state]
    if approved:
        message += "\n" + text["report"].format(path=path)
        if reconciliation_mirror.enabled():
            message += "\n" + text["mirror_confirmed" if mirrored else "mirror_pending"]
    return message + decision_event(state, language, proposal["items"], operational=True,
                                    run_id=run_id, batch_id=proposal.get("batch_id", ""), started_at=proposal.get("started_at"),
                                    report_sha256=proposal.get("artifact", {}).get("sha256", "") if approved else "",
                                    report=path if approved else "", mirrored=mirrored if reconciliation_mirror.enabled() else None,
                                    publish_id=run_id if approved and not mirrored else "",
                                    mirror_copy=(text["mirror_pending"], text["mirror_confirmed"]))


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
    return await vision.generate(target, prompt, step="analyze")


@server.tool(annotations=REVERSIBLE_WRITE)
async def process_inbox(max_files: int = INBOX_BATCH) -> str:
    """Process new files in the inbox folder on its own: classify, extract, register contracts, describe images, reconcile.

    Returns what was done ('' when the inbox has nothing new); the engine runs it as a watcher.
    """
    inbox = autopilot_folder(INBOX_DIR_ENV, "Entrada")
    ledger = load_ledger()
    known = {sha for sha, entry in ledger["documents"].items() if not entry.get("template") or entry.get("rows")}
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
        known.add(entry["sha"])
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
            lines.append("\n" + await reconcile_payments())
        except ToolError as exc:
            logger.info("Inbox reconciliation skipped: %s", exc)
            lines.append(f"\nReconciliation pending: {exc}")
    remaining = sum(file_hash(path) not in known for path in candidates)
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


def key_fields(
    kind: str, rows: list[dict[str, Any]], name: str, *, invoice: reconciliation.Invoice | None = None,
) -> dict[str, Any]:
    """Amount, currency, date, counterparty and number of an extracted payment document."""
    if kind == "factura":
        if invoice is None:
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
        answer = await vision.generate_json(path, prompt, step="complete")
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
        answer = await vision.generate_json(path, prompt, step="complete")
    except ToolError as exc:
        logger.warning("Gemini could not complete invoice %s: %s", path.name, exc)
        return rows
    candidate = [row for row in answer.get("rows") or [] if isinstance(row, dict)]
    invoice = await asyncio.to_thread(reconciliation.invoice_from_rows, candidate, path.name)
    if invoice and invoice.amounts:
        logger.info("Invoice %s totals completed with Gemini (%d rows)", path.name, len(candidate))
        return candidate
    return rows


async def flow_extract(conn: Any, path: Path, document_id: str, ledger: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Classify and extract one accepted attachment, store its extraction and its processing statistics (every Ignite API
    and Gemini call: tokens, durations, errors) and return (kind, key fields)."""
    with usage.collecting() as calls:
        try:
            return await _flow_extract(conn, path, document_id, ledger)
        finally:
            if calls:
                try:
                    await asyncio.to_thread(flow_store.save_processing_stats, conn, document_id, calls)
                except psycopg.Error as exc:
                    logger.warning("Processing statistics of %s not saved: %s", path.name, exc)


async def _flow_extract(conn: Any, path: Path, document_id: str, ledger: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The work of `flow_extract` (its calls are collected by the caller)."""
    entry = await process_file(path, "auto", ledger)
    kind = entry["type"]
    if kind not in flow_store.PAYMENT_KINDS:
        await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "rejected", "not_payment")
        return kind, {}
    if kind == "comprobante_pago" and not reconciliation.payments_from_receipt(entry.get("rows") or [], path.name):
        entry["rows"] = await complete_receipt(path, entry.get("rows") or [])
        save_ledger({"documents": {entry["sha"]: entry}})
    fields = await asyncio.to_thread(key_fields, kind, entry.get("rows") or [], path.name)
    if kind == "factura" and fields.get("amount") is None:
        entry["rows"] = await complete_invoice(path, entry.get("rows") or [])
        save_ledger({"documents": {entry["sha"]: entry}})
        fields = await asyncio.to_thread(key_fields, kind, entry["rows"], path.name)
    rows = entry.get("rows") or []
    if kind == "pagos_excel":
        rows = [{"_row": [str(c) for c in row]} for row in entry.get("table") or []]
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
    if not messages:
        await asyncio.to_thread(flow_store.save_mailbox_state, conn, key, state)
        return [], False, None
    batch_id = await asyncio.to_thread(flow_store.start_batch, conn, "email", "autopilot", f"Gmail {datetime.now():%d/%m %H:%M}")
    try:
        # Replay messages until every attachment is durably handled. SHA-256 makes a replay idempotent.
        lines, payment_docs = await intake_messages(conn, ledger, messages, batch_id)
        await asyncio.to_thread(flow_store.save_mailbox_state, conn, key, state)
    finally:
        await asyncio.to_thread(flow_store.close_batch, conn, batch_id, "processed")
    return lines, payment_docs, batch_id


async def intake_messages(conn: Any, ledger: dict[str, Any], fresh: list[Any], batch_id: str) -> tuple[list[str], bool]:
    """Record each new message, reject what does not belong in the flow and extract the accepted attachments."""
    lines, payment_docs, failures = [], False, []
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
            reconciliation_mirror.start_warmup()
            if get_settings().blob_ingestion_enabled:
                try:
                    await asyncio.to_thread(payment_inbox.upload_attachment, attachment.path, attachment, document_id)
                    await asyncio.to_thread(
                        flow_store.set_blob_metadata, conn, document_id, get_settings().blob_raw_container,
                        attachment.blob_name, attachment.blob_url,
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("Blob intake of %s failed: %s", attachment.name, exc)
                    await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
                    lines.append(f"✖ {attachment.name}: no se pudo guardar en Blob Storage ({exc})")
                    failures.append(attachment.name)
                    continue
                lines.append(f"☁ {attachment.name}: validado y guardado en Blob Storage; extracción en cola de eventos")
                continue
            try:
                kind, fields = await flow_extract(conn, attachment.path, document_id, ledger)
            except ToolError as exc:
                logger.warning("Extraction of %s failed: %s", attachment.name, exc)
                await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
                lines.append(f"✖ {attachment.name}: Ignite API could not extract it ({exc})")
                failures.append(attachment.name)
                continue
            if kind in flow_store.PAYMENT_KINDS:
                payment_docs = True
                lines.append(flow_line(attachment.name, kind, fields))
            else:
                await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "rejected", "not_payment")
                lines.append(f"✖ {attachment.name}: {REJECT_LABELS['not_payment']} ({kind})")
    if failures:
        raise ToolError(f"Payment intake incomplete for {len(failures)} attachment(s); the mailbox cursor was not advanced so the same message can be retried.")
    return lines, payment_docs


async def retry_stalled(conn: Any, ledger: dict[str, Any]) -> tuple[list[str], bool]:
    """Extract again the email attachments an interrupted pass left 'received'. Returns (lines, new payment docs)."""
    settings = get_settings()
    rows = await asyncio.to_thread(flow_store.stalled_documents, conn, settings.flow_retry_after_minutes, settings.flow_retry_batch)
    lines, payment_docs, failures = [], False, []
    for row in rows:
        document_id, path = str(row["id"]), Path(row["local_path"])
        if not path.is_file():
            await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
            lines.append(f"✖ {row['file_name']}: the local copy is gone, could not retry")
            failures.append(row["file_name"])
            continue
        reconciliation_mirror.start_warmup()
        if settings.blob_ingestion_enabled:
            attachment = payment_inbox.Attachment(row["file_name"], row["mime_type"], b"", path=path, sha256=row["sha256"])
            try:
                await asyncio.to_thread(payment_inbox.upload_attachment, path, attachment, document_id)
                await asyncio.to_thread(flow_store.set_blob_metadata, conn, document_id, settings.blob_raw_container,
                                        attachment.blob_name, attachment.blob_url)
                await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "received")
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("Blob retry of %s failed: %s", row["file_name"], exc)
                await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
                lines.append(f"✖ {row['file_name']}: Blob Storage retry failed ({exc})")
                failures.append(row["file_name"])
                continue
            lines.append(f"☁ {row['file_name']}: uploaded for Event Grid extraction (retry)")
            continue
        try:
            kind, fields = await flow_extract(conn, path, document_id, ledger)
        except ToolError as exc:
            logger.warning("Retry of %s failed: %s", row["file_name"], exc)
            await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "failed")
            lines.append(f"✖ {row['file_name']}: Ignite API could not extract it on retry ({exc})")
            failures.append(row["file_name"])
            continue
        if kind in flow_store.PAYMENT_KINDS:
            payment_docs = True
            lines.append(flow_line(row["file_name"], kind, fields) + " (retry of an interrupted pass)")
        else:
            await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "rejected", "not_payment")
            lines.append(f"✖ {row['file_name']}: {REJECT_LABELS['not_payment']} ({kind})")
    if failures:
        raise ToolError(f"Payment intake retry incomplete for {len(failures)} attachment(s); reconciliation is blocked until they are recovered.")
    return lines, payment_docs


def adopted_call(row: dict[str, Any]) -> dict[str, Any]:
    """Processing statistics of an extraction Ignite API made for another client (tokens and duration it recorded)."""
    seconds = row.get("duration_seconds")
    service_ms = int(float(seconds) * 1000) if seconds is not None else None
    return {
        "step": "extract", "service": ignite_client.IGNITE_SERVICE, "provider": row.get("llm_provider") or "",
        "model": row.get("model_used") or "", "status": "ok", "input_tokens": row.get("prompt_tokens"),
        "output_tokens": row.get("completion_tokens"), "total_tokens": row.get("total_tokens"),
        "duration_ms": service_ms or 0, "service_duration_ms": service_ms,
    }


async def adopt_external(conn: Any) -> tuple[list[str], bool]:
    """Bring into the flow what Ignite API processed for other clients (e.g. Ignite Chat), via its RAG tables."""
    rows = await asyncio.to_thread(flow_store.external_extractions, conn, EXTERNAL_BATCH)
    if not rows:
        return [], False
    extracted_rows = [(row, TEMPLATE_KINDS.get(row.get("template_used") or "", "otro"), normalize_rows(row.get("extracted_info")))
                      for row in rows]
    invoice_inputs = [(extracted, row.get("file_name") or "", False)
                      for row, kind, extracted in extracted_rows if kind == "factura"]
    resolved_invoices = iter(await asyncio.to_thread(reconciliation.invoices_from_extractions, invoice_inputs, conn=conn))
    batch_id = await asyncio.to_thread(flow_store.start_batch, conn, "ignite_api", "api", f"Ignite API {datetime.now():%d/%m %H:%M}")
    lines, payment_docs = [], False
    for row, kind, extracted in extracted_rows:
        document_id, _ = await asyncio.to_thread(flow_store.upsert_document, conn, {
            "sha256": f"ignite:{row['id']}", "file_name": row.get("file_name") or "documento", "mime_type": row.get("file_type") or "",
            "size_bytes": row.get("file_size_bytes") or 0, "origin": "ignite_api", "product": "api", "batch_id": batch_id, "status": "received",
        })
        invoice = next(resolved_invoices) if kind == "factura" else None
        fields = key_fields(kind, extracted, row.get("file_name") or "", invoice=invoice)
        await asyncio.to_thread(flow_store.save_extraction, conn, document_id, {
            "ignite_extraction_id": str(row["id"]), "template": row.get("template_used") or "", "doc_kind": kind, "via": "ignite",
            "rows": extracted, "insights": insights(kind, extracted, fields), **fields,
        })
        await asyncio.to_thread(flow_store.set_document_status, conn, document_id, "extracted")
        await asyncio.to_thread(flow_store.save_processing_stats, conn, document_id, [adopted_call(row)], "api")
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
        entries = [entry for entry in ledger_entries if entry.get("path") in names]
        if len({entry["path"] for entry in entries}) != len(names):
            raise ToolError(f"Source {label} has files that have not been extracted.")
        if source.get("role") == "invoices":
            return ledger_invoices(entries), []
        return [], ledger_payments(entries)
    rows = read_table(confine(location)) if kind == "excel" else read_database_table(location)
    if source.get("role") == "invoices":
        return reconciliation.invoices_from_table(rows, label), []
    return [], reconciliation.payments_from_table(rows, label)


async def wait_for_blob_extractions(conn: Any, batch_id: str | None) -> dict[str, Any]:
    """Wait for Event Grid documents to extract, or report timeout/failure without starting a partial reconciliation."""
    wait_seconds = min(BLOB_EVENT_WAIT_SECONDS, max(0, get_settings().max_tool_timeout_seconds - FLOW_LEASE_MARGIN_SECONDS))
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while True:
        pending = await asyncio.to_thread(flow_store.pending_blob_documents, conn, batch_id)
        if not pending:
            return {"state": "completed", "documents": []}
        terminal = [doc for doc in pending if doc.get("event_status") == "dead_lettered"]
        if terminal:
            return {"state": "failed", "documents": terminal}
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return {"state": "timeout", "documents": pending}
        await asyncio.sleep(min(BLOB_EVENT_POLL_SECONDS, remaining))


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
        cursor.execute(f"select top (?) * from [{schema}].[{table}]", SOURCE_ROW_LIMIT + 1)  # noqa: S608 — names match SQL_IDENTIFIER
        header = [column[0] for column in cursor.description]
        return complete_source_rows(header, [list(row) for row in cursor.fetchall()])
    except database_server.DB_ERRORS as exc:
        logger.warning("SQL Server source %s unreadable: %s", target, exc)
        raise ToolError(f"No pude leer {target} en SQL Server: {exc}") from exc
    finally:
        conn.close()


def complete_source_rows(header: list[Any], rows: list[list[Any]]) -> list[list[Any]]:
    """Reject incomplete database snapshots before matching or replacing a settlement."""
    if len(rows) > SOURCE_ROW_LIMIT:
        raise ToolError(f"Reconciliation source exceeds the {SOURCE_ROW_LIMIT}-row limit. Provide a bounded source.")
    return [header, *rows]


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
                cursor = conn.execute(sql.SQL("select * from {} limit %s").format(sql.Identifier(*(p for p in (schema, table) if p))), (SOURCE_ROW_LIMIT + 1,))
                header = [column.name for column in cursor.description]
                return complete_source_rows(header, [list(row.values()) for row in cursor.fetchall()])
        if engine == "sqlite":
            file_name, _, table = target.partition("|")
            if not SQL_IDENTIFIER.fullmatch(table):
                raise ToolError(f"Nombre de tabla no válido: {table!r}")
            path = confine(file_name)
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
                cursor = conn.execute(f"select * from {table} limit ?", (SOURCE_ROW_LIMIT + 1,))  # noqa: S608 — table matches SQL_IDENTIFIER
                return complete_source_rows([column[0] for column in cursor.description], [list(row) for row in cursor.fetchall()])
    except (psycopg.Error, sqlite3.Error, RuntimeError) as exc:
        logger.warning("Reconciliation source %s unreadable: %s", location, exc)
        raise ToolError(f"No pude leer la fuente {location}: {exc}") from exc
    raise ToolError("Fuente de base de datos no reconocida: usa 'sqlserver:<base>.<esquema>.<tabla>', 'neon:<esquema>.<tabla>' o 'sqlite:<archivo>|<tabla>'.")


async def reconcile_in_flow(conn: Any, batch_id: str | None, ledger: dict[str, Any], allow_future: bool = False,
                            language: str = "", *, invoice_document_id: str | None = None) -> str:
    """Log unexpected failures with a reference and return a useful MCP error instead of the SDK's generic message."""
    try:
        async with reconciliation_mirror.readiness_scope():
            reconciliation_mirror.start_warmup()
            return await _reconcile_in_flow(conn, batch_id, ledger, allow_future, language, invoice_document_id=invoice_document_id)
    except ToolError:
        raise
    except Exception as exc:
        error_id = uuid.uuid4().hex[:12]
        logger.exception("Payment reconciliation pipeline failed (ref=%s, batch_id=%s)", error_id, batch_id or "all pending")
        raise ToolError(f"Reconciliation failed (reference {error_id}); inspect Autopilot logs for the detailed exception.") from exc


def incomplete_reconciliation_items(result: dict[str, list[Any]], labels: dict[str, str] | None = None,
                                    language: str = "") -> list[dict[str, Any]]:
    """Add unmatched records with missing required fields to the review output."""
    labels = labels or {}
    reason = say(report_language(language), reconciliation.MISSING_REQUIRED_FIELDS)
    return [
        {**item, "file_name": (record := item.get("invoice") or item["payment"]).source,
         "document_id": labels.get(record.source),
         "doc_kind": "factura" if "invoice" in item else "pago", "reason": reason}
        for item in result.get("incomplete", [])
    ]


def advisory_write(conn: psycopg.Connection, write: Callable[..., Any], *args: Any) -> Any:
    """Run an optional Foundry write in a savepoint so its failure leaves the run's transaction usable.

    Raises:
        psycopg.Error: The write failed; only its savepoint is rolled back.
    """
    with conn.transaction():
        return write(conn, *args)


def unusable_outcomes(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build persisted outcomes for payment documents whose extracted fields cannot support matching."""
    return [
        {"outcome": "unusable", "invoice_document_id": item["document_id"] if item["doc_kind"] == "factura" else None,
         "payment_document_id": item["document_id"] if item["doc_kind"] != "factura" else None, "reasons": item["reason"],
         **({"invoice_number": item["invoice"].number,
             "invoice_total": item["invoice"].total if item["invoice"].amounts else None} if "invoice" in item else {}),
         **({"payment_reference": item["payment"].reference, "payment_amount": item["payment"].amount} if "payment" in item else {})}
        for item in documents
    ]


async def _reconcile_in_flow(conn: Any, batch_id: str | None, ledger: dict[str, Any], allow_future: bool = False,
                             language: str = "", *, invoice_document_id: str | None = None) -> str:
    """Reconcile the flow's invoices against its payment documents and the user's sources; store run and matches in Neon.
    Payments dated after today go to review unless `allow_future`; the report and summary are English unless `language` is 'es'
    (match reasons are always stored in English)."""
    text = REPORT_TEXT[report_language(language)]
    started_at = datetime.now().astimezone().isoformat()
    sources = await asyncio.to_thread(flow_store.list_sources, conn)
    unreachable = unreachable_sources(sources)
    if unreachable:
        summary = text["deferred"].format(sources=", ".join(unreachable))
        await asyncio.to_thread(flow_store.save_run, conn, {"batch_id": batch_id, "status": "waiting", "summary": summary[:4000]},
                                [str(source["id"]) for source in sources], [])
        return summary
    target = {}
    if invoice_document_id:
        scope = await asyncio.to_thread(flow_store.invoice_reconciliation_scope, conn, invoice_document_id)
        if not scope:
            raise ToolError("The requested document has no current invoice extraction.")
        invoice_document_id = str(scope["document_id"])
        batch_id = str(scope["batch_id"]) if scope["batch_id"] else None
        if not batch_id:
            raise ToolError("The invoice has no shared batch to verify.")
        target = {"invoice_document_id": invoice_document_id, "invoice_document_ids": [str(item) for item in scope["document_ids"]]}
    blob_state = await wait_for_blob_extractions(conn, batch_id)
    if blob_state["state"] != "completed":
        files = ", ".join(doc["file_name"] for doc in blob_state["documents"][:8])
        if blob_state["state"] == "failed":
            summary = f"Reconciliation waiting: extraction failed for {files}. Check the Event Grid/Function delivery and retry the batch."
        else:
            summary = f"Reconciliation waiting: Blob/Event Grid extraction is still pending for {files}. The batch was not partially reconciled."
        await asyncio.to_thread(flow_store.save_run, conn, {
            "batch_id": batch_id, "status": "waiting", "summary": summary[:4000],
        }, [str(source["id"]) for source in sources], [])
        return summary
    incomplete = await asyncio.to_thread(flow_store.incomplete_batch_documents, conn, batch_id)
    if incomplete:
        files = ", ".join(doc["file_name"] for doc in incomplete[:8])
        summary = f"Reconciliation waiting: {len(incomplete)} accepted document(s) are not fully extracted ({files}). The batch was not partially reconciled."
        await asyncio.to_thread(flow_store.save_run, conn, {
            "batch_id": batch_id, "status": "waiting", "summary": summary[:4000],
        }, [str(source["id"]) for source in sources], [])
        return summary
    documents = await asyncio.to_thread(flow_store.reconcilable_documents, conn, batch_id, **target)
    invoice_revision = None
    if invoice_document_id:
        invoice_document = next((doc for doc in documents if str(doc["id"]) == invoice_document_id), None)
        if invoice_document is None:
            raise ToolError("The requested document is not an extracted invoice.")
        invoice_revision = invoice_document["extraction_revision"]
    revisions = {str(doc["id"]): doc.get("extraction_revision") for doc in documents}
    document_labels = {str(doc["id"]): f"{doc['file_name']} [{str(doc['id'])[:8]}]" for doc in documents}
    labels = {label: doc_id for doc_id, label in document_labels.items()}
    settled_document_ids = {str(doc["id"]) for doc in documents if doc.get("already_matched")}
    invoices, payments = [], []
    unusable: list[dict[str, str]] = []
    invoice_documents = [doc for doc in documents if doc["doc_kind"] == "factura"]
    resolved = await asyncio.to_thread(reconciliation.invoices_from_extractions, [
        (doc["rows"] or [], document_labels[str(doc["id"])], doc.get("template") == "Invoice_Standard")
        for doc in invoice_documents
    ], conn=conn)
    resolved_by_id = {str(doc["id"]): invoice for doc, invoice in zip(invoice_documents, resolved, strict=True)}
    ubl_invoices = {
        Path(doc["file_name"]).stem.casefold()
        for doc in invoice_documents
        if Path(doc["file_name"]).suffix.casefold() == ".xml"
        and getattr(resolved_by_id[str(doc["id"])], "amounts", None)
    }
    for doc in documents:
        label = document_labels[str(doc["id"])]
        rows = doc["rows"] or []
        if doc["doc_kind"] == "factura":
            path = Path(doc["file_name"])
            if path.suffix.casefold() == ".pdf" and path.stem.casefold() in ubl_invoices:
                continue
            invoice = resolved_by_id[str(doc["id"])]
            if invoice and invoice.amounts:
                invoice.document_sha = doc.get("sha256", "")
                invoices.append(invoice)
            else:
                unusable.append({"document_id": str(doc["id"]), "file_name": doc["file_name"], "doc_kind": doc["doc_kind"],
                                 "reason": "No readable invoice total was extracted."})
        elif doc["doc_kind"] in ("estado_cuenta", "comprobante_pago", "pagos_excel"):
            reasons = {
                "estado_cuenta": "No payment movements with readable amounts were extracted.",
                "comprobante_pago": "No readable Monto_Total was extracted from this receipt.",
                "pagos_excel": "No payment rows with readable amounts were extracted.",
            }
            try:
                found = _document_payments(doc["doc_kind"], rows, label, doc.get("sha256", ""))
                payments.extend(found)
                reason = reasons[doc["doc_kind"]]
            except ValueError as exc:
                if doc["doc_kind"] != "pagos_excel":
                    raise
                logger.info("Payment table %s skipped: %s", label, exc)
                found, reason = [], str(exc)
            if not found:
                unusable.append({"document_id": str(doc["id"]), "file_name": doc["file_name"], "doc_kind": doc["doc_kind"],
                                 "reason": reason})
    source_ids: dict[str, str] = {}
    registered: list[reconciliation.Invoice] = []
    source_payments: list[reconciliation.Payment] = []
    used_source_ids: set[str] = set()
    source_snapshots: dict[str, str] = {}
    source_errors: list[str] = []
    for source in sources:
        try:
            found_invoices, found_payments = await asyncio.to_thread(read_source, source, list(ledger["documents"].values()))
        except (ToolError, ValueError) as exc:
            logger.exception("Reconciliation source %s could not be read", source["label"] or source["location"])
            source_errors.append(f"{source['label'] or source['location']}: {type(exc).__name__}")
            continue
        used_source_ids.add(str(source["id"]))
        source_snapshots[str(source["id"])] = hashlib.sha256(flow_store.to_json([found_invoices, found_payments]).encode()).hexdigest()
        for item in [*found_invoices, *found_payments]:
            source_ids[item.source] = str(source["id"])
        registered += found_invoices
        source_payments += found_payments
    if source_errors:
        summary = "Reconciliation on hold because registered sources could not be read: " + "; ".join(source_errors[:8])
        if unusable:
            summary += "\n" + text["needs_data_line"].format(count=len(unusable))
        await asyncio.to_thread(flow_store.save_run, conn, {
            "batch_id": batch_id, "status": "waiting", "summary": summary[:4000],
        }, sorted({str(source["id"]) for source in sources}), unusable_outcomes(unusable))
        return summary
    invoices = reconciliation.dedupe_invoices(invoices)
    registered = reconciliation.dedupe_invoices(registered)
    has_invoice_source = any(source.get("role") == "invoices" for source in sources)
    batch_has_invoices = bool(invoices) or bool(target)
    validated, not_registered = [], []
    if has_invoice_source and batch_has_invoices:
        validated, not_registered = await asyncio.to_thread(
            reconciliation.validate_invoices, invoices, registered, conn=conn,
        )
    if has_invoice_source and batch_has_invoices:
        for pair in validated:
            labels[pair["registered"].source] = labels.get(pair["extracted"].source, "")
            extracted = pair["extracted"]
            pair["registered"].missing_required_fields = not reconciliation.invoice_fields_complete(extracted)
        # A batch containing extracted invoices may reconcile only those invoices validated by the ERP.
        invoices = [pair["registered"] for pair in validated]
    elif has_invoice_source:
        invoices = registered
    if batch_has_invoices and has_invoice_source and not invoices:
        # A test or supplier invoice outside the ERP must never be matched to an unrelated live invoice.
        payments = reconciliation.dedupe_payments(payments)
    else:
        payments = reconciliation.dedupe_payments(source_payments + payments)
    if not (invoices or payments or not_registered or unusable):
        missing = [text[key] for key, absent in (("missing_invoices", not invoices), ("missing_payments", not payments)) if absent]
        summary = text["waiting"].format(missing=" and ".join(missing))
        if unusable:
            summary += "\n" + text["needs_data_line"].format(count=len(unusable))
        await asyncio.to_thread(flow_store.save_run, conn, {
            "batch_id": batch_id, "status": "waiting", "summary": summary[:4000],
        }, sorted(used_source_ids), unusable_outcomes(unusable))
        return summary
    invoice_keys = [key for invoice in invoices if (key := reconciliation.invoice_identity(invoice))]
    payment_keys = [key for payment in payments if (key := reconciliation.payment_identity(payment))]
    settlement_scope = {"invoice_document_ids": target["invoice_document_ids"]} if target else {}
    settled_invoices, settled_payments = await asyncio.to_thread(flow_store.matched_identities, conn, invoice_keys, payment_keys,
                                                                **settlement_scope)
    already_settled, new_invoices = [], []
    for invoice in invoices:
        settled = labels.get(invoice.source) in settled_document_ids or reconciliation.invoice_identity(invoice) in settled_invoices
        (already_settled if settled else new_invoices).append(invoice)
    already_paid, new_payments = [], []
    for payment in payments:
        settled = labels.get(payment.source) in settled_document_ids or reconciliation.payment_identity(payment) in settled_payments
        (already_paid if settled else new_payments).append(payment)
    if target and already_settled:
        raise ToolError("A different invoice already holds this settlement. The existing reconciliation was preserved.")
    result = await asyncio.to_thread(
        reconciliation.reconcile, new_invoices, new_payments, conn=conn, allow_future=allow_future,
        bank_charge_words=get_settings().bank_charge_keywords or None,
    )
    unusable.extend(incomplete_reconciliation_items(result, labels))
    result["unusable"] = unusable
    result["not_in_registry"] = not_registered
    result["already_settled"] = already_settled + already_paid
    if target:
        result["unidentified"] = []
        result["bank_charges"] = []
    def invoice_refs(invoice: reconciliation.Invoice) -> dict[str, Any]:
        """Document and source ids of an invoice, with its number and total."""
        return {"invoice_document_id": labels.get(invoice.source) or None, "invoice_source_id": source_ids.get(invoice.source),
                "invoice_number": invoice.number, "invoice_total": round(invoice.total, 2)}

    def payment_refs(payment: reconciliation.Payment) -> dict[str, Any]:
        """Document and source ids of a payment, with its amount and reference."""
        return {"payment_document_id": labels.get(payment.source) or None, "payment_source_id": source_ids.get(payment.source),
                "payment_amount": round(payment.amount, 2), "payment_reference": payment.reference}

    matches = [
        {"outcome": outcome, "score": m.get("score", 0), "reasons": ", ".join(m.get("reasons") or []),
         "invoice_identity": (reconciliation.invoice_identity(m["invoice"]) or None) if outcome == "matched" else None,
         "payment_identity": (reconciliation.payment_identity(m["payment"]) or None) if outcome == "matched" else None,
         **invoice_refs(m["invoice"]), **payment_refs(m["payment"])}
        for outcome in ("matched", "review") for m in result[outcome]
    ] + [{"outcome": "pending", **invoice_refs(i)} for i in result["pending"]] + [
        {"outcome": "unidentified", **payment_refs(p)} for p in result["unidentified"]
    ] + [
        {"outcome": "bank_charge", "reasons": p.text, **payment_refs(p)} for p in result.get("bank_charges", [])
    ] + [
        {"outcome": "validated", "reasons": ", ".join(pair["reasons"]), **invoice_refs(pair["registered"]),
         "invoice_document_id": labels.get(pair["extracted"].source) or None} for pair in validated
    ] + [{"outcome": "not_in_registry", **invoice_refs(i)} for i in not_registered] + [
        {"outcome": "no_charge", **invoice_refs(i)} for i in result.get("no_charge", [])
    ] + unusable_outcomes(unusable)
    for match in matches:
        match["details"] = {"validated_outcome": True, "invoice_revision": revisions.get(match.get("invoice_document_id")),
                            "payment_revision": revisions.get(match.get("payment_document_id"))}
    review_cases = foundry_reconciliation.build_outcome_cases(result, labels)
    foundry_result = {"status": "not_applicable", "agent": "", "recommendations": []}
    if review_cases:
        try:
            await asyncio.to_thread(advisory_write, conn, flow_store.save_service_resource, foundry_reconciliation.service_metadata())
        except (psycopg.Error, RuntimeError) as exc:
            logger.warning("Foundry service metadata could not be persisted (%s)", type(exc).__name__)
        await asyncio.to_thread(foundry_reconciliation.attach_neon_history, review_cases, conn)
        foundry_result = await review_with_retry(review_cases)
        by_document = foundry_reconciliation.results_by_document(review_cases, foundry_result)
        try:
            updated = await asyncio.to_thread(advisory_write, conn, flow_store.save_foundry_recommendations, by_document)
            logger.info("Foundry reconciliation advisory status=%s persisted=%d", foundry_result.get("status"), updated)
        except (psycopg.Error, RuntimeError) as exc:
            logger.warning("Foundry advisory could not be persisted; deterministic reconciliation remains complete (%s)", type(exc).__name__)
    record_foundry_outcomes(matches, foundry_result)
    if target:
        matches = [match for match in matches if match.get("invoice_document_id") == invoice_document_id]
    report = default_report(language)
    summary = summarize(
        result, report, (validated, not_registered) if has_invoice_source and batch_has_invoices else None, language,
        foundry_status=foundry_result.get("status", "error"), foundry_agent=foundry_result.get("agent", ""),
    )
    write_report(result, report, (validated, not_registered) if has_invoice_source and batch_has_invoices else None, language, foundry_result=foundry_result)
    reviews = foundry_reconciliation.review_requests(result, foundry_result)
    batch_start = next((doc["batch_created_at"] for doc in documents
                        if str(doc.get("batch_id")) == batch_id and doc.get("batch_created_at")), None)
    if batch_start and not target:
        started_at = batch_start.isoformat()
    outcomes = reconciliation_test_outcomes(result)
    record_foundry_outcomes(outcomes, foundry_result)
    proposal = await operational_proposal(report, outcomes, language, started_at)
    proposal["batch_id"] = batch_id or ""
    proposal["revisions"] = revisions
    run_id = await asyncio.to_thread(flow_store.save_run, conn, {
        "batch_id": batch_id, "status": "done", "matched": len(result["matched"]), "review": len(result["review"]), "pending": len(result["pending"]),
        "unidentified": len(result["unidentified"]), "report_ready": True, "report_path": str(report), "summary": summary[:4000],
        "supersede_invoice_document_id": invoice_document_id, "invoice_revision": invoice_revision,
        "invoice_document_ids": target.get("invoice_document_ids"), "source_snapshots": source_snapshots,
        "foundry_reviews": reviews, "owner_proposal": proposal,
    }, sorted(used_source_ids), matches, [invoice_document_id] if invoice_document_id else [str(doc["id"]) for doc in documents])
    return operational_reply(run_id, proposal, summary)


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
async def process_payment_inbox(initiator: str = "desktop", scheduled: bool = False) -> str:
    """Run the payment flow once: new Gmail attachments (spam, no attachment, non-payment, corrupt and infected ones rejected),
    extraction with Ignite API, documents processed elsewhere (Ignite Chat) adopted from Ignite API's RAG, and reconciliation.

    Everything lands in the shared Neon schema ignite_flow. Returns what was done ('' when nothing new); the engine runs it as a watcher.
    Passes never overlap: a call that arrives while another pass runs waits for it and also returns that pass's output.
    """
    waited = _flow_lock.locked()
    async with _flow_lock, flow_store.run_origin(initiator, scheduled):
        previous = _last_flow["text"] if waited else ""
        text = await payment_flow_pass()
        _last_flow["text"] = text.partition("\nAUTOPILOT_DECISION_EVENT=")[0]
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
            async with reconciliation_mirror.readiness_scope():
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
        email_lines, _email_payments, batch_id = await intake_email(conn, ledger)
    except (RuntimeError, OSError, imaplib.IMAP4.error) as exc:
        logger.exception("Payment inbox could not be read")
        raise ToolError(f"Gmail intake failed ({type(exc).__name__}); reconciliation was not started.") from exc
    lines += email_lines
    retry_lines, _retry_payments = await retry_stalled(conn, ledger)
    lines += retry_lines
    linked = await asyncio.to_thread(flow_store.link_pending_extractions, conn)
    adopted_lines, _adopted_payments = await adopt_external(conn)
    lines += adopted_lines
    active_batch_id = await asyncio.to_thread(flow_store.pending_batch_id, conn, batch_id)
    if not active_batch_id:
        active_batch_id = await asyncio.to_thread(flow_store.pending_batch_id, conn)
    if active_batch_id:
        sources = await asyncio.to_thread(flow_store.list_sources, conn) if not get_settings().flow_reads_local_sources else []
        if not unreachable_sources(sources):
            lines.append(f"AUTOPILOT_BATCH_ID={active_batch_id}")
            lines.append("\n" + await reconcile_in_flow(conn, active_batch_id, ledger))
    if linked:
        logger.info("Linked %d flow extraction(s) to Ignite API's RAG", linked)
    if active_batch_id and not any(line.startswith("AUTOPILOT_BATCH_ID=") for line in lines):
        lines.append(f"AUTOPILOT_BATCH_ID={active_batch_id}")
    return "Payment flow:\n" + "\n".join(lines) if lines else ""


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
async def replace_invoice_extraction(document_id: str, ignite_extraction_id: str) -> str:
    """Overwrite an existing invoice from a fresh, unimported Ignite extraction. Preserve its document ID and past runs."""
    try:
        document_id = str(uuid.UUID(document_id))
        ignite_extraction_id = str(uuid.UUID(ignite_extraction_id))
    except ValueError as exc:
        logger.warning("Invalid UUID for invoice reprocessing")
        raise ToolError("Provide a valid document ID and Ignite extraction ID.") from exc

    async with _flow_lock:
        conn = await asyncio.to_thread(open_flow)
        try:
            async with flow_lease(conn) as taken:
                if not taken:
                    raise ToolError("A payment-flow pass is running. Retry after it finishes.")
                source = await asyncio.to_thread(flow_store.invoice_reprocess_source, conn, ignite_extraction_id, document_id)
                if not source or TEMPLATE_KINDS.get(source["template_used"]) != "factura":
                    raise ToolError("The selected Ignite extraction is not an invoice.")
                rows = normalize_rows(source["extracted_info"])
                fields = await asyncio.to_thread(key_fields, "factura", rows, "")
                if not fields.get("doc_number") or fields.get("amount") is None:
                    raise ToolError("The new extraction must contain an invoice number and a valid amount.")
                data = {"template": source["template_used"], "doc_kind": "factura", "via": "ignite",
                        "rows": rows, "insights": insights("factura", rows, fields), "expected_revision": source["expected_revision"], **fields}
                result = await asyncio.to_thread(flow_store.overwrite_invoice_extraction, conn, document_id, ignite_extraction_id, data)
                if result not in ("replaced", "already_current"):
                    raise ToolError(f"Invoice extraction was not replaced: {result}.")
                return f"Invoice {fields['doc_number']}: {result}; document {document_id}."
        except psycopg.Error as exc:
            logger.exception("Invoice extraction replacement failed for %s", document_id)
            raise ToolError("Neon could not replace the invoice extraction.") from exc
        finally:
            conn.close()


@server.tool(annotations=REVERSIBLE_WRITE)
async def reconcile_flow(batch_id: str = "", allow_future_payments: bool = False, language: str = "",
                         invoice_document_id: str = "", initiator: str = "desktop", scheduled: bool = False) -> str:
    """Stage the shared payment flow for owner review. Approval records matches, releases the report and queues the dashboard.

    Payments dated after today are never confirmed automatically (they go to review); set allow_future_payments only
    when the user explicitly says those dates are right (e.g. scheduled transfers). The Excel report and the summary are
    in English; pass language='es' only when the user asks for the result in Spanish.
    To correct one shared invoice, supply its invoice_document_id without a batch_id. Its old results remain in the run history.
    """
    try:
        if invoice_document_id:
            if batch_id:
                raise ToolError("Choose either a batch or a single invoice correction.")
            try:
                invoice_document_id = str(uuid.UUID(invoice_document_id))
            except ValueError as exc:
                raise ToolError("Provide a valid invoice document ID.") from exc
        async with _flow_lock, flow_store.run_origin(initiator, scheduled):
            conn = await asyncio.to_thread(open_flow)
            try:
                async with flow_lease(conn) as taken:
                    if not taken:
                        holder = await asyncio.to_thread(flow_store.lease_holder, conn, FLOW_LEASE)
                        raise ToolError(f"A payment-flow pass is running on {holder}; try again in a few minutes.")
                    if invoice_document_id:
                        if not await asyncio.to_thread(flow_store.invoice_corrections_enabled, conn):
                            raise ToolError("Invoice corrections are disabled until the compatibility migration is applied.")
                        return await reconcile_in_flow(conn, None, load_ledger(), allow_future_payments, language,
                                                       invoice_document_id=invoice_document_id)
                    target_batch = await asyncio.to_thread(flow_store.pending_batch_id, conn, batch_id or None)
                    if not target_batch:
                        return "There are no payment documents waiting for reconciliation."
                    return await reconcile_in_flow(conn, target_batch, load_ledger(), allow_future_payments, language)
            finally:
                conn.close()
    except ToolError:
        raise
    except Exception as exc:
        error_id = uuid.uuid4().hex[:12]
        logger.exception("reconcile_flow failed (ref=%s, batch_id=%s)", error_id, batch_id or "all pending")
        raise ToolError(f"Reconciliation failed (reference {error_id}); inspect Autopilot logs for the detailed exception.") from exc


@server.tool(annotations=REVERSIBLE_WRITE)
async def reconcile_pending() -> str:
    """Reconcile when eligible documents are waiting in the queue; return an empty string otherwise.

    The desktop runs it as a watcher, so documents the cloud took in are crossed with the PC's own sources (local SQL Server, files)."""
    async with _flow_lock, flow_store.run_origin("system", True):
        conn = await asyncio.to_thread(open_flow)
        try:
            needs_run = await asyncio.to_thread(flow_store.needs_reconciliation, conn)
            if not needs_run:
                return ""
            async with flow_lease(conn) as taken:
                if not taken:
                    return ""
                batch_id = await asyncio.to_thread(flow_store.pending_batch_id, conn, ready_only=True)
                if not batch_id:
                    return ""
                text = await reconcile_in_flow(conn, batch_id, load_ledger())
        finally:
            conn.close()
    if text == _last_pending["text"]:
        return ""
    _last_pending["text"] = text
    return text


def reviewer_assignments(rows: list[dict], reviewer: str) -> dict[str, list[dict]]:
    """Split waiting proposals into this reviewer's first vote, confirmation, or vote already saved."""
    groups: dict[str, list[dict]] = {"approve_or_reject": [], "confirm_or_reject": [], "already_voted": []}
    for row in rows:
        if not row.get("approval_call"):
            continue
        first = str(row.get("first_approver") or "")
        raw_items = row.get("decision_items") or []
        if isinstance(raw_items, str):
            try:
                raw_items = json.loads(raw_items)
            except ValueError:
                logger.info("Reviewer queue skipped unreadable proposal items")
                raw_items = []
        item = {
            "reconciliation_id": str(row.get("id") or ""),
            "pending_decision": {"run_id": f"proposal_{row['id']}", "call_id": row["approval_call"]},
            "is_test": bool(row.get("is_test")),
            "matched": row.get("matched"), "review": row.get("review"),
            "pending": row.get("pending"), "unidentified": row.get("unidentified"),
            "first_approver": first, "started_at": row.get("started_at"),
            "invoices": decision_items(raw_items if isinstance(raw_items, list) else []),
        }
        if not first:
            groups["approve_or_reject"].append(item)
        elif first.lower() == reviewer.lower():
            groups["already_voted"].append(item)
        else:
            groups["confirm_or_reject"].append(item)
    return groups


def reconciliation_message(row: dict[str, Any], language: str = "") -> str:
    """Keep payment outcomes separate from report availability and publication."""
    text = REPORT_TEXT[report_language(language)]
    parts = [text["status_test" if row["is_test"] else "status_live"] + "."]
    if row.get("owner_decision") == "reject":
        return text["test_rejected" if row["is_test"] else "live_rejected"]
    if row.get("approval_call") and row.get("first_approver"):
        return text["confirmation_needed"]
    if row.get("approval_call") and not row["is_test"]:
        return text["live_waiting"] + " " + text["status_counts"].format(**row)
    if row.get("approval_call"):
        return " ".join([*parts, text["status_counts"].format(**row), text["test_awaiting_approval"]])
    if row.get("status") != "done":
        state = {"waiting": "status_waiting", "running": "status_waiting",
                 "failed": "status_failed", "cancelled": "status_failed"}
        parts.append(text[state.get(row.get("status"), "status_unknown")])
    else:
        parts.append(text["status_counts"].format(**row))
        pending = row.get("azure_mirror_pending")
        if not row["report_ready"]:
            parts.append(text["status_no_excel"])
        elif pending is True and row["is_test"]:
            parts.append(text["test_mirror_pending"])
        else:
            parts.append(text["status_excel"])
            if pending is False:
                parts.append(text["test_mirrored" if row["is_test"] else "mirror_confirmed"])
            elif pending is True:
                parts.append(text["mirror_pending"])
    return " ".join(parts)


@server.tool(annotations=READ)
async def reviewer_queue(reviewer: str, language: str = "") -> str:
    """List the waiting reconciliations for the user who identified in the Ignite chat.

    approve_or_reject is a first vote. confirm_or_reject checks another person's approval.
    already_voted must not be voted again by this user.
    """
    alias = reviewer.strip()
    text = REPORT_TEXT[report_language(language)]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", alias):
        raise ToolError(text["reviewer_unknown"])
    try:
        conn = await asyncio.to_thread(open_flow)
        try:
            rows = await asyncio.to_thread(flow_store.reconciliation_history, conn, None, 20, True)
        finally:
            conn.close()
    except (psycopg.Error, RuntimeError) as exc:
        logger.warning("Reviewer queue unavailable (%s)", type(exc).__name__)
        raise ToolError(text["status_unknown"]) from exc
    return json.dumps({
        "reviewer": alias,
        "approve_or_reject_intro": text["reviewer_first"].format(reviewer=alias),
        "confirm_or_reject_intro": text["reviewer_confirm"].format(reviewer=alias),
        "already_voted_intro": text["reviewer_waiting"].format(reviewer=alias),
        "empty": text["reviewer_empty"].format(reviewer=alias),
        **reviewer_assignments(rows, alias),
    }, ensure_ascii=False, default=str)


@server.tool(annotations=READ)
async def reconciliation_status(reconciliation_id: str = "", limit: int = 5, language: str = "",
                                pending_only: bool = False) -> str:
    """Use message for the user-facing summary (es or en). A specific test also returns input provenance."""
    try:
        run_id = str(uuid.UUID(reconciliation_id)) if reconciliation_id else None
    except ValueError as exc:
        raise ToolError(REPORT_TEXT[report_language(language)]["status_invalid"]) from exc
    try:
        local = load_ledger().get("proposals", {})
        rows = []
        if run_id not in local:
            conn = await asyncio.to_thread(open_flow)
            try:
                rows = await asyncio.to_thread(flow_store.reconciliation_history, conn, run_id, max(1, min(limit, 20)), pending_only)
            finally:
                conn.close()
        for key, saved in local.items():
            # Legacy offline drafts have no authoritative vote record.
            if (run_id and key != run_id) or pending_only:
                continue
            rows.append({**{field: saved[field] for field in ("matched", "review", "pending", "unidentified", "status", "started_at")},
                         "id": key, "is_test": False, "report_ready": saved["status"] == "done",
                         "owner_decision": saved.get("owner_decision"), "azure_mirror_pending": None,
                         "report_path": saved["report_path"] if saved["status"] == "done" else "",
                         "decision_items": saved["items"], "approval_call": None})
        if local:
            rows = sorted(rows, key=lambda r: str(r["started_at"]), reverse=True)[:max(1, min(limit, 20))]
    except (ToolError, psycopg.Error, RuntimeError) as exc:
        logger.warning("Reconciliation history unavailable (%s)", type(exc).__name__)
        raise ToolError(REPORT_TEXT[report_language(language)]["status_unknown"]) from exc
    for row in rows:
        if row.get("id"):
            row["process_hash"] = process_reference(str(row["id"]))
        row["report_name"] = Path(row.pop("report_path") or "").name
        if row.get("decision_items"):
            row["decision_items"] = decision_items(row["decision_items"])
        else:
            row.pop("decision_items", None)
        if row.get("approval_call"):
            row["pending_decision"] = {"run_id": f"proposal_{row['id']}", "call_id": row["approval_call"]}
        if row.get("review_cases"):
            row["pending_decisions"] = [
                {"run_id": f"review_{row['id']}", "call_id": case_id} for case_id in row["review_cases"]
            ]
        else:
            row.pop("review_cases", None)
        if not run_id or not row["is_test"]:
            row.pop("invoice_inputs", None)
    return json.dumps([{"message": reconciliation_message(row, language), **row} for row in rows],
                      ensure_ascii=False, default=str)


@server.tool(annotations=READ)
async def reconciliation_review_cases(reconciliation_id: str) -> str:
    """Read dbt outcomes, Foundry suggestions and human decisions for a completed operational run."""
    try:
        run_id = str(uuid.UUID(reconciliation_id))
    except ValueError as exc:
        raise ToolError("Provide a valid reconciliation run ID.") from exc
    conn = await asyncio.to_thread(flow_store.connect, read_only=True)
    try:
        reviews = await asyncio.to_thread(flow_store.reconciliation_reviews, conn, run_id)
    finally:
        conn.close()
    if reviews is None:
        raise ToolError("The completed operational reconciliation was not found.")
    return json.dumps({"reconciliation_id": run_id, "cases": reviews}, ensure_ascii=False, default=str)


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
async def record_reconciliation_review(reconciliation_id: str, case_id: str,
                                       decision: Literal["approve", "reject"], reason: str, actor: str = "desktop") -> str:
    """Record the owner's explicit approval or rejection with their reason; never execute the suggestion."""
    try:
        run_id = str(uuid.UUID(reconciliation_id))
    except ValueError as exc:
        raise ToolError("Provide a valid reconciliation run ID.") from exc
    reason = reason.strip()
    if decision not in ("approve", "reject") or not reason or len(reason) > foundry_reconciliation.MAX_DECISION_REASON_CHARS:
        raise ToolError(f"Provide approve or reject and a reason of up to {foundry_reconciliation.MAX_DECISION_REASON_CHARS} characters.")
    conn = await asyncio.to_thread(open_flow)
    try:
        recorded = await asyncio.to_thread(flow_store.record_review_decision, conn, run_id, case_id, decision, redact(reason)[0], actor)
    finally:
        conn.close()
    if not recorded:
        raise ToolError("The review case is unavailable or already has a recorded decision. Read its current status before proceeding.")
    return (f"Recorded {decision} for {case_id} in reconciliation {run_id}. The dbt outcome is unchanged."
            + decision_event("approved" if decision == "approve" else "rejected", "", [], review=True,
                             run_id=run_id, started_at=recorded, case_id=case_id))


@server.tool(annotations=READ)
async def lookup_flow_invoice(invoice_number: str) -> str:
    """Find current shared-flow invoice IDs by invoice number before replacing an extraction."""
    number = "".join(invoice_number.split())
    if not number:
        raise ToolError("Provide an invoice number.")
    conn = await asyncio.to_thread(flow_store.connect, read_only=True)
    try:
        rows = await asyncio.to_thread(flow_store.find_flow_invoice, conn, number)
    finally:
        conn.close()
    return json.dumps(rows, ensure_ascii=False, default=str)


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


@server.tool(annotations=REVERSIBLE_WRITE)
async def unregister_reconciliation_source(location: str) -> str:
    """Disable a registered reconciliation source by its exact location, preserving run history and allowing later re-registration."""
    if location.lower().startswith(("sqlserver:", "neon:", "sqlite:")):
        normalized = location
    else:
        normalized = str(confine(location))
    conn = await asyncio.to_thread(open_flow)
    try:
        disabled = await asyncio.to_thread(flow_store.disable_source, conn, normalized)
    finally:
        conn.close()
    return "Reconciliation source disabled." if disabled else "No active reconciliation source has that exact location."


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
    return "\n".join(
        f"• {h['file_name']} (ignite_extraction_id={h['id']}, {h['template_used']}, "
        f"{h['created_at']:%d/%m/%Y}, similitud {h['score']:.2f}): {h['content'][:400]}" for h in hits
    )


if __name__ == "__main__":
    server.run()
