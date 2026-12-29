"""Shared document extraction, ledger, contracts and image tools."""

import asyncio
import csv
import hashlib
import json
import os
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import openpyxl
import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.module_config import module_value
from backend.integrations.ignite_rows import normalize_rows
from mcp_servers.business import document_fields, ignite_client, vision
from mcp_servers.shared.common import confine, server_data_dir, setup_server_logging

INBOX_DIR_ENV = "AUTOPILOT_DOCUMENTS_INBOX"
"""Env var with the documents inbox folder (default ~/Documents/Autopilot/Entrada)."""

logger = setup_server_logging("documents")

TABLE_KIND = module_value("documents_server", "table_kind")
"""Configured document type for local spreadsheets."""

_postprocessors: dict[str, Callable] = {}


def register_postprocessor(kind: str, callback: Callable) -> None:
    """Associate an extraction type with a single enrichment function."""
    if kind in _postprocessors:
        raise ValueError(f"Duplicate document postprocessor: {kind}")
    _postprocessors[kind] = callback


def enrich(path: Path, entry: dict) -> bool:
    """Apply the registered enrichment to fresh and cached documents."""
    callback = _postprocessors.get(entry.get("type"))
    return callback(path, entry) if callback else False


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
        return TABLE_KIND
    name = path.stem.lower().replace("_", " ")
    for keywords, doc_type in NAME_HINTS:
        if any(keyword in name for keyword in keywords):
            return doc_type
    return "imagen" if path.suffix.lower() in IMAGE_SUFFIXES else "otro"


async def classify(path: Path) -> str:
    """Classify a file: spreadsheets locally, otherwise Gemini (file name as fallback)."""
    if path.suffix.lower() in TABLE_SUFFIXES:
        return TABLE_KIND
    if vision.available():
        try:
            labels = {key: description for key, (_, description) in DOCUMENT_TYPES.items() if key != TABLE_KIND}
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


async def process_file(path: Path, doc_type: str = "auto", ledger: dict[str, Any] | None = None,
                       refresh: bool = False, *, persist: bool = True, cached_only: bool = False,
                       cache_lookup: Callable | None = None) -> dict[str, Any]:
    """Classify, extract and record one file, reusing its cached entry unless refreshed."""
    ledger = ledger if ledger is not None else load_ledger()
    sha = file_hash(path)
    cached = ledger["documents"].get(sha)
    if not refresh and cached and (not cached.get("template") or cached.get("rows")) and doc_type in ("auto", cached.get("type")):
        if enrich(path, cached) and persist:
            save_ledger({"documents": {sha: cached}})
        return {**cached, "extraction_source": "local_ledger_cache"} if cached_only else cached
    if cached_only and cache_lookup:
        try:
            shared = await asyncio.to_thread(cache_lookup, sha)
        except (psycopg.Error, RuntimeError) as exc:
            logger.warning("Shared document cache lookup failed (%s)", type(exc).__name__)
            shared = None
        if shared and shared["rows"]:
            return {"sha": sha, "name": path.name, "path": str(path), "type": doc_type,
                    "template": DOCUMENT_TYPES[doc_type][0], "via": "ignite", "rows": shared["rows"],
                    "extraction_source": shared["source"], "document_id": shared.get("document_id"),
                    "autopilot_extraction_id": shared.get("autopilot_extraction_id"),
                    "ignite_extraction_id": shared.get("ignite_extraction_id")}
    if cached_only and doc_type != TABLE_KIND:
        raise ToolError(f"Test input {path.name} has no cached extraction. Test runs cannot upload to the shared Ignite API.")
    kind = doc_type if doc_type in DOCUMENT_TYPES and doc_type != "auto" else await classify(path)
    template = DOCUMENT_TYPES[kind][0]
    entry: dict[str, Any] = {
        "sha": sha, "name": path.name, "path": str(path), "type": kind, "template": template,
        "at": datetime.now().isoformat(timespec="seconds"), "rows": [], "via": "", "summary": "",
    }
    if kind == TABLE_KIND:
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
    enrich(path, entry)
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
        values = [f"{k}: {document_fields.clean(v)}" for k, v in row.items() if document_fields.clean(v)]
        blocks.append(f"Fila {index}: " + " · ".join(values))
    more = f"\n… {len(rows) - limit} filas más" if len(rows) > limit else ""
    return "\n".join(blocks) + more if blocks else "(sin datos extraídos)"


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
    if entry["type"] == TABLE_KIND:
        return f"{target.name}: hoja de pagos con {len(entry.get('table') or [])} filas."
    if entry.get("contract"):
        return f"{target.name} (contrato):\n" + json.dumps(entry["contract"], ensure_ascii=False, indent=1)
    if entry["type"] == "imagen":
        return f"{target.name} (imagen): {entry['summary']}"
    extraction_id = entry.get("ignite_extraction_id")
    reference = f"\nIgnite extraction ID: {extraction_id}" if extraction_id else ""
    return f"{target.name} → {entry['type']} ({entry['via']}):{reference}\n" + rows_text(entry.get("rows") or [])


def contract_record(entry: dict[str, Any], path: Path) -> dict[str, Any]:
    """Build a contracts-registry record from a ledger entry (labor contracts via Ignite API, others via Gemini)."""
    if entry["type"] == "contrato_laboral":
        row = (entry.get("rows") or [{}])[0]
        clean = document_fields.clean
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
    end = document_fields.parse_date(record.get("fecha_fin"))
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
