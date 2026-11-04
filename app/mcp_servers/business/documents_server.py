"""Documents MCP server: Ignite API extraction, payment reconciliation, contracts and images.

Every file is classified (Gemini, or the file name when Gemini is unavailable), extracted
with the matching Ignite API template and kept in a ledger (`<data>/documents/ledger.json`,
keyed by file hash, so a file is never extracted twice). Invoices are reconciled against
bank statements, payment receipts or payment spreadsheets into an Excel report. Contracts
go to a registry with their end and notice dates; `contracts_due` warns before they expire.
`process_inbox` does all of it on its own for every new file dropped in the inbox folder
(the engine runs it as a watcher and emails what it did).
"""

import csv
import hashlib
import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import openpyxl
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from openpyxl.styles import Font

from mcp_servers.business import ignite_client, reconciliation, vision
from mcp_servers.shared.common import confine, setup_server_logging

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

INBOX_BATCH = 5
"""Files processed per inbox run (keeps each run under the tool timeout)."""

CONTRACT_MILESTONES = (30, 7, 1)
"""Days before an end or notice date at which a contract alert is sent (once each)."""

server = MCPServer("documents", instructions="Documents through Ignite API: invoices, payment reconciliation, contracts and images.")


def data_folder() -> Path:
    """Return `<data>/documents`, creating it."""
    folder = Path(os.getenv("AUTOPILOT_DATA_DIR", ".")) / "documents"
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


def write_report(result: dict[str, list[Any]], target: Path) -> Path:
    """Write the reconciliation to an Excel workbook (Conciliados, Revisar, Facturas pendientes, Pagos sin identificar)."""
    book = openpyxl.Workbook()
    sheets = {
        "Conciliados": (
            ["Factura", "Emisor", "Fecha factura", "Total factura", "Fecha pago", "Monto pago", "Referencia",
             "Detalle pago", "Confianza", "Motivos", "Archivo factura", "Archivo pago"],
            [[m["invoice"].number, m["invoice"].issuer, _fmt_date(m["invoice"].issued), m["invoice"].total, _fmt_date(m["payment"].paid),
              m["payment"].amount, m["payment"].reference, m["payment"].text, m["confidence"], ", ".join(m["reasons"]),
              m["invoice"].source, m["payment"].source]
             for m in result["matched"]],
        ),
        "Revisar": (["Factura", "Total factura", "Monto pago", "Fecha pago", "Detalle pago", "Puntaje", "Motivos"],
                    [[m["invoice"].number, m["invoice"].total, m["payment"].amount, _fmt_date(m["payment"].paid), m["payment"].text, m["score"], ", ".join(m["reasons"])]
                     for m in result["review"]]),
        "Facturas pendientes": (["Factura", "Emisor", "Receptor", "Fecha", "Total", "Moneda", "Archivo"],
                                [[i.number, i.issuer, i.receiver, _fmt_date(i.issued), i.total, i.currency, i.source] for i in result["pending"]]),
        "Pagos sin identificar": (["Fecha", "Monto", "Tipo", "Referencia", "Detalle", "Archivo"],
                                  [[_fmt_date(p.paid), p.amount, p.direction, p.reference, p.text, p.source] for p in result["unidentified"]]),
    }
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


def summarize(result: dict[str, list[Any]], report: Path) -> str:
    """Short text summary of a reconciliation."""
    lines = [
        f"Conciliación: {len(result['matched'])} conciliadas, {len(result['review'])} para revisar, "
        f"{len(result['pending'])} facturas pendientes de pago, {len(result['unidentified'])} pagos sin identificar.",
        f"Reporte: {report}",
    ]
    for match in result["matched"][:10]:
        lines.append(f"✔ {match['invoice'].number or match['invoice'].source} ({match['invoice'].total:,.2f}) ↔ pago {match['payment'].amount:,.2f} "
                     f"del {_fmt_date(match['payment'].paid)} [{match['confidence']}]")
    for invoice in result["pending"][:10]:
        lines.append(f"⏳ Pendiente: {invoice.number or invoice.source} · {invoice.issuer} · {invoice.total:,.2f} {invoice.currency}")
    return "\n".join(lines)


async def run_reconciliation(entries: list[dict[str, Any]], output: Path, tolerance: float, days_window: int) -> tuple[dict[str, list[Any]], Path]:
    """Reconcile the invoices and payments among ledger entries and write the report."""
    invoices, payments = ledger_invoices(entries), ledger_payments(entries)
    if not invoices:
        raise ToolError("No hay facturas con montos legibles para conciliar.")
    if not payments:
        raise ToolError("No hay pagos (estado de cuenta, comprobantes o Excel de pagos) para conciliar.")
    result = reconciliation.reconcile(invoices, payments, tolerance, days_window)
    return result, write_report(result, output)


def default_report() -> Path:
    """Path of a new timestamped reconciliation report in the reports folder."""
    return autopilot_folder("AUTOPILOT_DOCUMENTS_REPORTS", "Reportes") / f"Conciliacion_{datetime.now():%Y%m%d_%H%M}.xlsx"


@server.tool(annotations=READ)
def document_types() -> str:
    """List the document types Autopilot recognizes and the Ignite API template used for each."""
    lines = [f"{key}: {description}" + (f" → Ignite API {template}" if template else "") for key, (template, description) in DOCUMENT_TYPES.items()]
    return "\n".join(lines) + f"\nBandeja automática: {autopilot_folder('AUTOPILOT_DOCUMENTS_INBOX', 'Entrada')}"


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
                             tolerance: float = 0.01, days_window: int = 60) -> str:
    """Reconcile invoices against payments and write an Excel report.

    `invoices` / `payments` are files or folders (PDF, images, Excel/CSV of payments). When both are
    empty, everything already in the ledger (inbox and earlier extractions) is reconciled.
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
    output = confine(output_path) if output_path else default_report()
    result, report = await run_reconciliation(entries, output, tolerance, days_window)
    ledger["last_reconciliation"] = {"at": datetime.now().isoformat(timespec="seconds"), "report": str(report),
                                     "matched": len(result["matched"]), "pending": len(result["pending"])}
    save_ledger(ledger)
    return summarize(result, report)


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
    inbox = autopilot_folder("AUTOPILOT_DOCUMENTS_INBOX", "Entrada")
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
            lines.append(f"📄 {path.name}: contrato registrado — {contract_line(registry['contracts'][entry['sha']])}")
        elif entry["type"] in ("factura", "estado_cuenta", "comprobante_pago", "pagos_excel"):
            money_docs = True
            lines.append(f"🧾 {path.name}: {entry['type']} · {entry['summary']} ({entry['via']}, {elapsed:.0f} s)")
        elif entry["type"] == "imagen":
            lines.append(f"🖼 {path.name}: {entry['summary'][:300]}")
        else:
            lines.append(f"• {path.name}: {entry['type']} · {entry['summary'] or 'guardado'}")
    if money_docs:
        try:
            result, report = await run_reconciliation(list(ledger["documents"].values()), default_report(), 0.01, 60)
            lines.append("\n" + summarize(result, report))
        except ToolError as exc:
            logger.info("Inbox reconciliation skipped: %s", exc)
            lines.append(f"\nConciliación pendiente: {exc}")
    remaining = len([p for p in candidates if file_hash(p) not in set(ledger["documents"])])
    if remaining:
        lines.append(f"\nQuedan {remaining} archivo(s) para la próxima pasada.")
    return f"Procesé {len(new_files)} archivo(s) de {inbox}:\n" + "\n".join(lines)


if __name__ == "__main__":
    server.run()
