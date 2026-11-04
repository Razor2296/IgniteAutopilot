"""Office MCP server: Excel/Word/PowerPoint round trips, backups, confinement and tool risk (real files, tmp dir)."""

import logging

import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.business import office_server
from mcp_servers.shared.common import AccessDenied

logger = logging.getLogger(__name__)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A temp workspace root and data dir."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(root))
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path / "data"))
    return root


def test_excel_create_append_and_read(workspace):
    """Rows written with a header can be appended to and read back."""
    path = str(workspace / "pagos.xlsx")
    office_server.excel_write(path, [["F001", 120.5]], header=["Factura", "Monto"])
    office_server.excel_write(path, [["F002", 80]], mode="append")
    text = office_server.excel_read(path)
    assert "Factura\tMonto" in text and "F001\t120.5" in text and "F002\t80" in text


def test_excel_overwrite_keeps_backup(workspace, tmp_path):
    """Recreating a sheet replaces its rows and leaves a backup of the previous file."""
    path = str(workspace / "r.xlsx")
    office_server.excel_write(path, [["old"]])
    result = office_server.excel_write(path, [["new"]])
    assert "Respaldo" in result and list((tmp_path / "data" / "backups").rglob("*_r.xlsx"))
    assert "old" not in office_server.excel_read(path)


def test_word_roundtrip(workspace):
    """Headings, bullets, paragraphs and a table survive a write/read cycle."""
    path = str(workspace / "informe.docx")
    office_server.word_create(path, "Conciliación", "# Resumen\n- 3 facturas pagadas\nTodo cuadra.", table=[["Factura", "Estado"], ["F001", "Pagada"]])
    text = office_server.word_read(path)
    assert "# Resumen" in text and "3 facturas pagadas" in text and "F001 | Pagada" in text


def test_pptx_roundtrip(workspace):
    """A deck with a cover and one content slide is readable."""
    path = str(workspace / "deck.pptx")
    office_server.pptx_create(path, "Cierre de mes", [{"title": "Pagos", "bullets": ["12 conciliados", "2 pendientes"], "notes": "ojo"}])
    text = office_server.pptx_read(path)
    assert "Cierre de mes" in text and "12 conciliados" in text and "Notas: ojo" in text


def test_paths_outside_workspace_are_denied(workspace, tmp_path):
    """Office tools never touch files outside the allowed folders."""
    with pytest.raises(AccessDenied):
        office_server.excel_write(str(tmp_path / "fuera.xlsx"), [["x"]])


def test_wrong_extension_is_rejected(workspace):
    """Each tool only accepts its own format."""
    with pytest.raises(office_server.ToolError):
        office_server.word_create(str(workspace / "x.txt"), "t", "c")


def minimal_pdf(text: str) -> bytes:
    """Build a valid one-page PDF (with xref) showing `text` in Helvetica."""
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj" % number + body + b"endobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def test_pdf_read_extracts_text(workspace):
    """Selectable PDF text is returned page by page."""
    path = workspace / "cv.pdf"
    path.write_bytes(minimal_pdf("Julian Curay CV"))
    assert "Julian Curay CV" in office_server.pdf_read(str(path))


def test_export_pdf_defaults_next_to_source(workspace, monkeypatch):
    """export_pdf writes <name>.pdf beside the source through Microsoft 365 (COM mocked)."""
    calls = []

    def fake_convert(source, target):
        """Pretend Office exported the file."""
        calls.append((source.name, target.name))
        target.write_bytes(b"%PDF-1.7")

    monkeypatch.setattr(office_server, "convert_to_pdf", fake_convert)
    office_server.word_create(str(workspace / "cv.docx"), "CV", "Hola")
    assert "Exporté cv.docx" in office_server.export_pdf(str(workspace / "cv.docx"))
    assert calls == [("cv.docx", "cv.pdf")] and (workspace / "cv.pdf").is_file()
    with pytest.raises(office_server.ToolError):
        office_server.export_pdf(str(workspace / "cv.docx"), str(workspace / "cv.txt"))


def test_office_risks():
    """Reads and backed-up writes run alone."""
    assert resolve_risk(office_server.READ) is Risk.READ
    assert resolve_risk(office_server.REVERSIBLE_WRITE) is Risk.WRITE
