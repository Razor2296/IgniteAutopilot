"""Payment flow: Gmail filters (spam, no attachment, non-payment, corrupt, virus), intake into the shared Neon schema,
key fields, IGV handling and the schema's relations (Neon, IMAP, Ignite API and Defender are faked)."""

import asyncio
import io
import json
import logging
import subprocess
from email.message import EmailMessage
from pathlib import Path

import pytest
from PIL import Image

from mcp_servers.business import documents_server, flow_store, payment_inbox, reconciliation

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder."""


def mail(subject: str, body: str = "", attachments: tuple[tuple[str, bytes], ...] = (), headers: dict | None = None) -> bytes:
    """Build a raw RFC 822 message."""
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = "proveedor@example.com", "me@example.com", subject
    message["Message-ID"] = f"<{abs(hash(subject))}@example.com>"
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(body or "Hola")
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return message.as_bytes()


def png_bytes() -> bytes:
    """A valid small PNG."""
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_filters_spam_missing_attachments_and_non_payment_mail():
    """Spam headers or failed DMARC/SPF, no attachment and non-payment content are rejected with their reason."""
    invoice = (("Factura_F001-1.txt", b"FACTURA F001-1 Total 100"),)
    assert payment_inbox.parse_message("1", mail("Factura de octubre", attachments=invoice)).reject_reason is None
    assert payment_inbox.parse_message("2", mail("Factura", attachments=invoice, headers={"X-Spam-Flag": "YES"})).reject_reason == "spam"
    spoofed = {"Authentication-Results": "mx.google.com; spf=pass; dmarc=fail (p=REJECT) header.from=bank.com"}
    assert payment_inbox.parse_message("3", mail("Pago", attachments=invoice, headers=spoofed)).reject_reason == "spam"
    assert payment_inbox.parse_message("4", mail("Factura sin nada")).reject_reason == "no_attachment"
    party = payment_inbox.parse_message("5", mail("Fotos del cumpleaños", "¡Mira las fotos!", (("fiesta.png", png_bytes()),)))
    assert party.reject_reason == "not_payment"
    by_name = payment_inbox.parse_message("6", mail("Te envío esto", attachments=(("voucher_yape.png", png_bytes()),)))
    assert by_name.reject_reason is None


def test_unsupported_attachments_are_ignored():
    """Executables and archives never become documents; a mail with only those has no attachment."""
    inbound = payment_inbox.parse_message("7", mail("Factura", attachments=(("factura.exe", b"MZ"), ("pago.zip", b"PK"))))
    assert inbound.attachments == [] and inbound.reject_reason == "no_attachment"


@pytest.mark.parametrize(("name", "data", "corrupt"), [
    ("empty.pdf", b"", True),
    ("broken.pdf", b"%PDF-1.4 not really a pdf", True),
    ("ok.png", None, False),
    ("broken.png", b"\x89PNG garbage", True),
    ("broken.xlsx", b"PK not a zip", True),
    ("ok.txt", "Factura F001 S/ 10".encode(), False),
    ("binary.txt", b"\xff\xfe\x00bad", True),
])
def test_corrupt_files_are_detected(tmp_path, name, data, corrupt):
    """Empty, unreadable PDFs/images/Office files and undecodable text count as corrupt."""
    path = tmp_path / name
    path.write_bytes(png_bytes() if data is None else data)
    assert payment_inbox.is_corrupt(path) is corrupt


def test_defender_verdicts(tmp_path, monkeypatch):
    """Exit 2 = threat, 0 = clean, no scanner = unknown, file removed by real-time protection = threat."""
    target = tmp_path / "factura.pdf"
    target.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(payment_inbox, "defender_path", lambda: "C:/MpCmdRun.exe")
    for code, verdict in ((2, True), (0, False)):
        monkeypatch.setattr(payment_inbox.subprocess, "run", lambda args, **kw: calls.append((args, kw)) or subprocess.CompletedProcess(args, code))
        assert payment_inbox.scan_for_virus(target) is verdict
    args, kwargs = calls[0]
    assert args[1:4] == ["-Scan", "-ScanType", "3"] and "-DisableRemediation" in args and kwargs["creationflags"] == payment_inbox.NO_WINDOW
    monkeypatch.setattr(payment_inbox, "defender_path", lambda: "")
    assert payment_inbox.scan_for_virus(target) is None
    assert payment_inbox.scan_for_virus(tmp_path / "gone.pdf") is True


def test_store_attachment_rejects_and_deletes_infected_or_corrupt_files(tmp_path, monkeypatch):
    """Infected or corrupt attachments are rejected and removed; clean ones keep their path and hash."""
    inbound = payment_inbox.InboundMessage("9", "<m9>", "a@b.c", "Factura", None, "")
    monkeypatch.setattr(payment_inbox, "scan_for_virus", lambda path: path.name.endswith("virus.txt"))
    infected = payment_inbox.Attachment("virus.txt", "text/plain", b"Factura")
    payment_inbox.store_attachment(tmp_path, inbound, infected)
    assert infected.reject_reason == "virus" and not infected.path.exists()
    corrupt = payment_inbox.Attachment("factura.pdf", "application/pdf", b"%PDF broken")
    payment_inbox.store_attachment(tmp_path, inbound, corrupt)
    assert corrupt.reject_reason == "corrupt" and not corrupt.path.exists()
    clean = payment_inbox.Attachment("factura.txt", "text/plain", b"Factura F001-1 S/ 10")
    payment_inbox.store_attachment(tmp_path, inbound, clean)
    assert clean.reject_reason is None and clean.path.read_bytes() == clean.data and len(clean.sha256) == 64


class FakeImap:
    """IMAP double: a mailbox with fixed UIDs and raw messages."""

    def __init__(self, messages: dict[int, bytes], validity: str = "7") -> None:
        """Keep the mailbox."""
        self.messages, self.validity = messages, validity

    def select(self, mailbox, readonly=True):
        """Select a folder."""
        return "OK", [b"1"]

    def response(self, name):
        """UIDVALIDITY of the folder."""
        return name, [self.validity.encode()]

    def uid(self, command, *args):
        """UID SEARCH / FETCH."""
        if command == "search":
            return "OK", [" ".join(str(uid) for uid in self.messages).encode()]
        return "OK", [(b"1 (BODY[] {n}", self.messages[int(args[0])]), b")"]

    def logout(self):
        """Close."""
        return "BYE", []


def test_first_run_only_records_the_mailbox_position(monkeypatch):
    """History is never processed: the first run stores the last UID; later runs read only newer messages."""
    box = FakeImap({1: mail("Factura vieja"), 2: mail("Factura vieja 2")})
    monkeypatch.setattr(payment_inbox, "_imap", lambda: box)
    state: dict = {}
    assert payment_inbox.fetch_new(state) == [] and state["last_uid"] == 2
    box.messages[3] = mail("Factura nueva", attachments=(("Factura_9.txt", b"Factura 9 Total 10"),))
    new = payment_inbox.fetch_new(state)
    assert [m.subject for m in new] == ["Factura nueva"] and state["last_uid"] == 3
    box.validity = "8"
    assert payment_inbox.fetch_new(state) == [] and state["uidvalidity"] == "8"


class FakeFlow:
    """In-memory stand-in for the flow_store functions the intake uses."""

    def __init__(self) -> None:
        """Start empty."""
        self.messages, self.documents, self.extractions, self.batches = {}, {}, {}, {}

    def install(self, monkeypatch) -> None:
        """Patch flow_store with this fake."""
        monkeypatch.setattr(flow_store, "message_seen", lambda conn, mid: mid in self.messages)
        monkeypatch.setattr(flow_store, "start_batch", self.start_batch)
        monkeypatch.setattr(flow_store, "close_batch", lambda conn, bid, status: self.batches.__setitem__(bid, status))
        monkeypatch.setattr(flow_store, "record_message", lambda conn, data: self.messages.setdefault(data["message_id"], dict(data)) and data["message_id"])
        monkeypatch.setattr(flow_store, "upsert_document", self.upsert)
        monkeypatch.setattr(flow_store, "set_document_status", lambda conn, did, status, reason=None: self.documents[did].update(status=status, reject_reason=reason))
        monkeypatch.setattr(flow_store, "save_extraction", lambda conn, did, data: self.extractions.__setitem__(did, data))

    def start_batch(self, conn, origin, product, label):
        """Open a batch and return its id."""
        batch_id = f"b{len(self.batches)}"
        self.batches[batch_id] = "open"
        return batch_id

    def upsert(self, conn, data):
        """Insert by hash; return (id, previous status)."""
        for did, doc in self.documents.items():
            if doc["sha256"] == data["sha256"]:
                return did, doc["status"]
        did = f"d{len(self.documents)}"
        self.documents[did] = {"reject_reason": None, **data}
        return did, ""


def test_intake_rejects_and_extracts_into_the_shared_flow(tmp_path, monkeypatch):
    """A batch records rejected mails, rejected files and extracted payment documents with their key fields."""
    flow = FakeFlow()
    flow.install(monkeypatch)
    raw = {
        10: mail("Factura F001-888 y voucher", attachments=(("Factura_F001-888.txt", b"FACTURA"), ("voucher.txt", b"VOUCHER"), ("roto.pdf", b"%PDF x"))),
        11: mail("Hola"),
        12: mail("Factura", attachments=(("Factura.txt", b"F"),), headers={"X-Spam-Status": "Yes, score=9"}),
    }
    monkeypatch.setattr(payment_inbox, "fetch_new", lambda state: [payment_inbox.parse_message(str(uid), data) for uid, data in raw.items()])
    monkeypatch.setattr(payment_inbox, "intake_folder", lambda: tmp_path / "intake")
    monkeypatch.setattr(payment_inbox, "scan_for_virus", lambda path: False)
    monkeypatch.setattr(documents_server, "_load", lambda name, key: {key: {}})
    monkeypatch.setattr(documents_server, "_save", lambda name, data: None)
    monkeypatch.setattr(documents_server, "save_ledger", lambda ledger: None)
    rows = {
        "Factura_F001-888.txt": ("factura", [{"Numero_Factura": "F001-888", "Emisor": "Andina SAC", "Fecha_Factura": "03/11/2026",
                                              "Subtotal": "1983.05", "IVA": "356.95", "Importe_Total": "2340.00", "Moneda": "PEN"}]),
        "voucher.txt": ("comprobante_pago", [{"Monto_Total": "2340.00", "fecha_pago": "04/11/2026", "Referencia_Pago": "7781234",
                                             "Beneficiario": "Andina SAC", "Moneda": "PEN"}]),
    }

    async def fake_process(path, doc_type, ledger):
        """Return a ledger entry by original file name."""
        kind, extracted = rows[path.name.split("_", 2)[-1]]
        return {"type": kind, "rows": extracted, "template": "Invoice_Standard" if kind == "factura" else "Payment_Receipt", "via": "ignite"}

    monkeypatch.setattr(documents_server, "process_file", fake_process)
    lines, payments, batch = asyncio.run(documents_server.intake_email(object(), {"documents": {}}))
    assert payments is True and flow.batches[batch] == "processed"
    statuses = {doc["file_name"]: (doc["status"], doc["reject_reason"]) for doc in flow.documents.values()}
    assert statuses == {"Factura_F001-888.txt": ("extracted", None), "voucher.txt": ("extracted", None), "roto.pdf": ("rejected", "corrupt")}
    reasons = {m["subject"]: m.get("reject_reason") for m in flow.messages.values()}
    assert reasons["Hola"] == "no_attachment" and reasons["Factura"] == "spam" and reasons["Factura F001-888 y voucher"] is None
    invoice = next(x for did, x in flow.extractions.items() if flow.documents[did]["file_name"].startswith("Factura"))
    assert invoice["amount"] == 2340.0 and invoice["doc_number"] == "F001-888" and invoice["counterparty"] == "Andina SAC"
    assert any("Factura_F001-888.txt" in line for line in lines) and any("archivo dañado" in line for line in lines)


def test_invoice_total_already_including_tax_is_not_taxed_twice():
    """Importe_Total = Subtotal + IGV stays the total; a total without tax still gets the taxed candidate."""
    taxed = reconciliation.invoice_from_rows([{"Subtotal": "1983.05", "IVA": "356.95", "Importe_Total": "2340.00"}], "a")
    assert taxed.total == 2340.0 and 2696.95 not in taxed.amounts
    untaxed = reconciliation.invoice_from_rows([{"Subtotal": "100", "IVA": "18", "Importe_Total": "100"}], "b")
    assert untaxed.total == 118.0


def test_statement_insights_sum_deposits_and_withdrawals():
    """Bank statements get movement counts and totals for Ignite Chat."""
    rows = [{"Fecha_Movimiento": "01/11/2026", "Deposito": "100"}, {"Fecha_Movimiento": "02/11/2026", "Retiro": "40"},
            {"Fecha_Movimiento": "03/11/2026", "Deposito": "60"}]
    facts = documents_server.insights("estado_cuenta", rows, {})
    assert facts == {"rows": 3, "deposits": 2, "deposits_total": 160.0, "withdrawals": 1, "withdrawals_total": 40.0}


def test_shared_schema_relations():
    """The schema links messages, documents, extractions, Ignite API's RAG, runs, sources and matches with foreign keys."""
    ddl = flow_store.SCHEMA_SQL
    for relation in ("references ignite_flow.batches", "references ignite_flow.inbound_messages", "references ignite_flow.documents",
                     "references ignite_flow.reconciliation_runs", "references ignite_flow.reconciliation_sources", "references ignite.extractions"):
        assert relation in ddl, relation
    assert "sha256         text not null unique" in ddl and "create or replace view ignite_flow.v_batch_summary" in ddl


def test_flow_runs_as_a_watcher_and_the_agent_knows_it():
    """The desktop registry runs process_payment_inbox every 5 minutes with Neon access; the cloud node does not watch Gmail."""
    registry = json.loads((APP_DIR / "config" / "mcp_servers.json").read_text(encoding="utf-8"))["servers"]["documents"]
    watch = next(w for w in registry["watch"] if w["tool"] == "process_payment_inbox")
    assert watch["interval_seconds"] == 300 and "AUTOPILOT_DATABASE_URL" in registry["env"]
    cloud = json.loads((APP_DIR / "config" / "mcp_servers.cloud.json").read_text(encoding="utf-8"))["servers"]["documents"]
    assert "watch" not in cloud and "AUTOPILOT_DATABASE_URL" in cloud["env"]
    prompt = (APP_DIR / "backend" / "processors" / "agent.py").read_text(encoding="utf-8")
    assert all(name in prompt for name in ("process_payment_inbox", "flow_status", "search_ignite_rag", "register_reconciliation_source"))
