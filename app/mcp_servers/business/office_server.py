"""Office MCP server: read and create Excel, Word and PowerPoint files, read PDFs and export to PDF.

Files are handled with openpyxl, python-docx and python-pptx (no Office automation needed,
so it also works while Office is closed); PDFs are read with pypdf. `export_pdf` drives the
installed Microsoft 365 through COM in a hidden, separate instance (the user's open documents
are not touched). Paths are confined to the workspace roots and every overwrite keeps a
backup in `<data>/backups` (policy: reversible write, runs alone).
"""

import os
from pathlib import Path
from typing import Any

import docx
import openpyxl
import pptx
import pypdf
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from backend.core.module_config import module_value
from mcp_servers.shared.common import backup_file, confine, setup_server_logging

try:
    import pythoncom
    import win32com.client
except ImportError:  # Microsoft 365 automation only exists on Windows with pywin32
    pythoncom = None
    win32com = None

logger = setup_server_logging("office")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

REVERSIBLE_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Creating or overwriting a file with a backup, or opening it (policy: auto)."""

MAX_ROWS = module_value("office_server", "max_rows")
"""Upper bound of spreadsheet rows returned by one read."""

MAX_TEXT_CHARS = module_value("office_server", "max_text_chars")
"""Upper bound of text returned when reading a Word or PowerPoint file."""

EXCEL_SUFFIXES = tuple(module_value("office_server", "excel_suffixes"))
"""Spreadsheet formats openpyxl can read and write."""

MAX_PDF_PAGES = module_value("office_server", "max_pdf_pages")
"""Upper bound of PDF pages read in one call."""

PDF_EXPORT_SUFFIXES = tuple(module_value("office_server", "pdf_export_suffixes"))
"""Office formats `export_pdf` converts."""

WORD_PDF_FORMAT = 17
"""Word wdExportFormatPDF."""

EXCEL_PDF_FORMAT = 0
"""Excel xlTypePDF."""

POWERPOINT_PDF_FORMAT = 32
"""PowerPoint ppSaveAsPDF."""

server = MCPServer("office", instructions="Microsoft 365 files: read and create Excel, Word and PowerPoint documents.")


def _target(path: str, suffixes: tuple[str, ...]) -> Path:
    """Confine a path to the workspace and check its extension."""
    target = confine(path)
    if target.suffix.lower() not in suffixes:
        raise ToolError(f"{target.name} no es {' / '.join(suffixes)}.")
    return target


def _existing(path: str, suffixes: tuple[str, ...]) -> Path:
    """Like `_target`, and the file must exist."""
    target = _target(path, suffixes)
    if not target.is_file():
        raise ToolError(f"No existe {target}.")
    return target


def _cell(value: Any) -> str:
    """Render a cell value as short text."""
    if value is None:
        return ""
    text = str(value)
    return text if len(text) <= 120 else text[:120] + "…"


def sheet_to_text(sheet: Any, max_rows: int) -> str:
    """Render a worksheet as tab-separated rows with row numbers."""
    lines = []
    for index, row in enumerate(sheet.iter_rows(values_only=True), 1):
        if index > max_rows:
            lines.append(f"… ({sheet.max_row - max_rows} filas más)")
            break
        if any(value is not None for value in row):
            lines.append(f"{index}\t" + "\t".join(_cell(value) for value in row))
    return "\n".join(lines) or "(hoja vacía)"


@server.tool(annotations=READ)
def excel_read(path: str, sheet: str = "", max_rows: int = 200) -> str:
    """Read an Excel workbook: list its sheets and return the rows of one sheet (first by default)."""
    target = _existing(path, EXCEL_SUFFIXES)
    try:
        book = openpyxl.load_workbook(target, read_only=True, data_only=True)
    except (OSError, ValueError, KeyError) as exc:
        raise ToolError(f"No pude abrir {target.name}: {exc}") from exc
    try:
        names = book.sheetnames
        if sheet and sheet not in names:
            raise ToolError(f"No hay hoja '{sheet}'. Hojas: {', '.join(names)}")
        ws = book[sheet or names[0]]
        body = sheet_to_text(ws, max(1, min(max_rows, MAX_ROWS)))
    finally:
        book.close()
    return f"{target.name} · hojas: {', '.join(names)} · mostrando '{ws.title}'\n{body}"


@server.tool(annotations=REVERSIBLE_WRITE)
def excel_write(path: str, rows: list[list[Any]], sheet: str = "Hoja1", header: list[str] | None = None, mode: str = "create") -> str:
    """Write rows to an Excel file. mode 'create' replaces the sheet (backup kept); 'append' adds rows at the end."""
    target = _target(path, EXCEL_SUFFIXES)
    backup = backup_file(target)
    if target.is_file():
        book = openpyxl.load_workbook(target)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        book = openpyxl.Workbook()
        book.active.title = sheet
    if mode == "create" and sheet in book.sheetnames and (book[sheet].max_row > 1 or book[sheet].max_column > 1 or book[sheet]["A1"].value is not None):
        position = book.sheetnames.index(sheet)
        del book[sheet]
        book.create_sheet(sheet, position)
    ws = book[sheet] if sheet in book.sheetnames else book.create_sheet(sheet)
    empty = ws.max_row == 1 and ws["A1"].value is None
    if header and (mode == "create" or empty):
        ws.append(list(header))
        for column in range(1, len(header) + 1):
            ws.cell(row=ws.max_row, column=column).font = Font(bold=True)
    for row in rows:
        ws.append(list(row))
    for column in range(1, (ws.max_column or 0) + 1):
        width = max((len(_cell(cell.value)) for cell in ws[get_column_letter(column)]), default=8)
        ws.column_dimensions[get_column_letter(column)].width = min(max(10, width + 2), 60)
    try:
        book.save(target)
    except OSError as exc:
        raise ToolError(f"No pude guardar {target.name} (¿está abierto en Excel?): {exc}") from exc
    logger.info("excel_write %s: %d rows (%s)", target, len(rows), mode)
    return f"Guardé {len(rows)} filas en {target} (hoja '{sheet}')." + (f" Respaldo: {backup}" if backup else "")


@server.tool(annotations=READ)
def word_read(path: str) -> str:
    """Read a Word document: paragraphs (headings marked with #) and tables."""
    target = _existing(path, (".docx",))
    try:
        document = docx.Document(target)
    except (OSError, ValueError, KeyError) as exc:
        raise ToolError(f"No pude abrir {target.name}: {exc}") from exc
    parts = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style = (paragraph.style.name or "").lower() if paragraph.style is not None else ""
        level = style.replace("heading", "").strip() if style.startswith("heading") else ""
        parts.append(("#" * int(level) + " " if level.isdigit() else "") + text)
    for index, table in enumerate(document.tables, 1):
        parts.append(f"\n[Tabla {index}]")
        parts.extend(" | ".join(cell.text.strip() for cell in row.cells) for row in table.rows)
    text = "\n".join(parts) or "(documento vacío)"
    return text[:MAX_TEXT_CHARS]


@server.tool(annotations=REVERSIBLE_WRITE)
def word_create(path: str, title: str, content: str, table: list[list[str]] | None = None) -> str:
    """Create a Word document. content lines: '# ' / '## ' headings, '- ' bullets, other lines paragraphs. Optional table (first row = header)."""
    target = _target(path, (".docx",))
    backup = backup_file(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    document = docx.Document()
    if title:
        document.add_heading(title, level=0)
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("## "):
            document.add_heading(stripped[3:], level=2)
        elif stripped.startswith("# "):
            document.add_heading(stripped[2:], level=1)
        elif stripped.startswith(("- ", "* ")):
            document.add_paragraph(stripped[2:], style="List Bullet")
        else:
            document.add_paragraph(stripped)
    if table:
        grid = document.add_table(rows=0, cols=max(len(row) for row in table))
        grid.style = "Light Grid Accent 1"
        for row in table:
            cells = grid.add_row().cells
            for index, value in enumerate(row):
                cells[index].text = str(value)
    try:
        document.save(target)
    except OSError as exc:
        raise ToolError(f"No pude guardar {target.name} (¿está abierto en Word?): {exc}") from exc
    logger.info("word_create %s", target)
    return f"Creé {target}." + (f" Respaldo de la versión anterior: {backup}" if backup else "")


@server.tool(annotations=READ)
def pptx_read(path: str) -> str:
    """Read a PowerPoint presentation slide by slide (titles, text and notes)."""
    target = _existing(path, (".pptx",))
    try:
        deck = pptx.Presentation(target)
    except (OSError, ValueError, KeyError) as exc:
        raise ToolError(f"No pude abrir {target.name}: {exc}") from exc
    parts = []
    for index, slide in enumerate(deck.slides, 1):
        texts = [shape.text_frame.text.strip() for shape in slide.shapes if shape.has_text_frame and shape.text_frame.text.strip()]
        parts.append(f"--- Diapositiva {index} ---\n" + "\n".join(texts))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            parts.append("Notas: " + slide.notes_slide.notes_text_frame.text.strip())
    return ("\n".join(parts) or "(presentación vacía)")[:MAX_TEXT_CHARS]


@server.tool(annotations=REVERSIBLE_WRITE)
def pptx_create(path: str, title: str, slides: list[dict[str, Any]], subtitle: str = "") -> str:
    """Create a PowerPoint deck: a title slide, then one slide per item {title, bullets: [..], notes?}."""
    target = _target(path, (".pptx",))
    backup = backup_file(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    deck = pptx.Presentation()
    cover = deck.slides.add_slide(deck.slide_layouts[0])
    cover.shapes.title.text = title
    if subtitle and len(cover.placeholders) > 1:
        cover.placeholders[1].text = subtitle
    for item in slides:
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = str(item.get("title", ""))
        body = slide.placeholders[1].text_frame
        bullets = [str(b) for b in item.get("bullets") or []]
        body.text = bullets[0] if bullets else ""
        for bullet in bullets[1:]:
            body.add_paragraph().text = bullet
        if item.get("notes"):
            slide.notes_slide.notes_text_frame.text = str(item["notes"])
    try:
        deck.save(target)
    except OSError as exc:
        raise ToolError(f"No pude guardar {target.name} (¿está abierto en PowerPoint?): {exc}") from exc
    logger.info("pptx_create %s: %d slides", target, len(slides) + 1)
    return f"Creé {target} con {len(slides) + 1} diapositivas." + (f" Respaldo: {backup}" if backup else "")


@server.tool(annotations=READ)
def pdf_read(path: str, max_pages: int = 30) -> str:
    """Read the text of a PDF page by page (scanned PDFs without text need documents.extract_document)."""
    target = _existing(path, (".pdf",))
    try:
        reader = pypdf.PdfReader(target, strict=False)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ToolError(f"{target.name} está protegido con contraseña.")
        pages = reader.pages[: max(1, min(max_pages, MAX_PDF_PAGES))]
        texts = [f"--- Página {index} ---\n{(page.extract_text() or '').strip()}" for index, page in enumerate(pages, 1)]
    except (OSError, ValueError, pypdf.errors.PdfReadError) as exc:
        raise ToolError(f"No pude leer {target.name}: {exc}") from exc
    text = "\n".join(texts)
    if not any(t.split("\n", 1)[1] for t in texts):
        return f"{target.name} no tiene texto seleccionable (parece escaneado). Usa documents.extract_document para leerlo."
    more = f"\n… ({len(reader.pages) - len(pages)} páginas más)" if len(reader.pages) > len(pages) else ""
    return (text + more)[:MAX_TEXT_CHARS]


def convert_to_pdf(source: Path, target: Path) -> None:
    """Export an Office file to PDF with a hidden, separate Microsoft 365 instance (COM)."""
    pythoncom.CoInitialize()
    app = None
    try:
        suffix = source.suffix.lower()
        if suffix in (".docx", ".doc"):
            app = win32com.client.DispatchEx("Word.Application")
            app.Visible = False
            app.DisplayAlerts = 0
            document = app.Documents.Open(str(source), False, True)
            document.ExportAsFixedFormat(str(target), WORD_PDF_FORMAT)
            document.Close(False)
        elif suffix in (".xlsx", ".xlsm", ".xls"):
            app = win32com.client.DispatchEx("Excel.Application")
            app.Visible = False
            app.DisplayAlerts = False
            book = app.Workbooks.Open(str(source), 0, True)
            book.ExportAsFixedFormat(EXCEL_PDF_FORMAT, str(target))
            book.Close(False)
        else:
            app = win32com.client.DispatchEx("PowerPoint.Application")
            deck = app.Presentations.Open(str(source), True, False, False)
            deck.SaveAs(str(target), POWERPOINT_PDF_FORMAT)
            deck.Close()
    finally:
        if app is not None:
            try:
                app.Quit()
            except pythoncom.com_error as exc:
                logger.warning("Office instance did not quit cleanly: %s", exc)
        pythoncom.CoUninitialize()


@server.tool(annotations=REVERSIBLE_WRITE)
def export_pdf(path: str, output_path: str = "") -> str:
    """Export a Word, Excel or PowerPoint file to PDF with Microsoft 365 (same folder and name by default)."""
    if pythoncom is None:
        raise ToolError("Exportar a PDF necesita Microsoft 365 en Windows (pywin32).")
    source = _existing(path, PDF_EXPORT_SUFFIXES)
    target = confine(output_path) if output_path else source.with_suffix(".pdf")
    if target.suffix.lower() != ".pdf":
        raise ToolError("El archivo de salida debe terminar en .pdf.")
    backup = backup_file(target)
    try:
        convert_to_pdf(source, target)
    except pythoncom.com_error as exc:
        logger.error("PDF export failed for %s: %s", source, exc)
        raise ToolError(f"Microsoft 365 no pudo exportar {source.name} a PDF (¿está abierto con cambios sin guardar?).") from exc
    if not target.is_file():
        raise ToolError(f"Microsoft 365 no generó {target.name}.")
    logger.info("export_pdf %s -> %s", source, target)
    return f"Exporté {source.name} a {target}." + (f" Respaldo del PDF anterior: {backup}" if backup else "")


@server.tool(annotations=REVERSIBLE_WRITE)
def open_in_office(path: str) -> str:
    """Open an Office file (or any document in the workspace) with its default Microsoft 365 app."""
    target = confine(path)
    if not target.exists():
        raise ToolError(f"No existe {target}.")
    try:
        os.startfile(target)  # noqa: S606 - user-requested launch, risk handled by policy
    except OSError as exc:
        raise ToolError(f"No pude abrir {target.name}: {exc}") from exc
    return f"Abrí {target.name}."


if __name__ == "__main__":
    server.run()
