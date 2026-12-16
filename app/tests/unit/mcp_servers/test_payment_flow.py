"""Payment flow: Gmail filters (spam, no attachment, non-payment, corrupt, virus), intake into the shared Neon schema,
key fields, IGV handling and the schema's relations (Neon, IMAP, Ignite API and Defender are faked)."""

import asyncio
import io
import json
import logging
import subprocess
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import httpx
import openpyxl
import pytest
from PIL import Image

from mcp_servers.business import documents_server, flow_store, ignite_client, payment_inbox, reconciliation, usage, vision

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


def test_generated_workbook_is_not_reingested():
    """An old reconciliation export cannot block a fresh invoice attached to the same email."""
    raw = mail("Pago de factura", attachments=(
        ("Conciliacion_20261211_061142_722328.xlsx", b"generated workbook"),
        ("Factura F001-123.pdf", b"fresh invoice"),
    ))

    assert [attachment.name for attachment in payment_inbox.parse_message("1", raw).attachments] == ["Factura F001-123.pdf"]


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


def test_synthetic_e2e_sources_provide_match_and_foundry_review_cases(monkeypatch, reconciliation_sql):
    """The E2E sources include three deterministic matches and one deliberate human-review candidate."""
    fixtures = APP_DIR / "dbt_objects" / "seeds" / "conciliacion_pagos" / "neon"
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(fixtures))
    invoice_path = str(fixtures / "e2e_facturas.csv")
    payment_path = str(fixtures / "e2e_pagos.csv")

    invoices, no_payments = documents_server.read_source(
        {"kind": "excel", "location": invoice_path, "label": "E2E invoices", "role": "invoices"}, []
    )
    no_invoices, payments = documents_server.read_source(
        {"kind": "excel", "location": payment_path, "label": "E2E payments", "role": "payments"}, []
    )
    result = reconciliation.reconcile(invoices, payments, today=date(2026, 11, 30))

    assert not no_payments and not no_invoices
    assert {item.number for item in invoices} == {"FAC-2026-001", "FAC-2026-002", "FAC-2026-003", "FAC-2026-004"}
    assert len(payments) == 4
    assert len(result["matched"]) == 3
    assert len(result["review"]) == 1 and result["review"][0]["score"] == 40
    assert not result["pending"] and not result["unidentified"]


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
    monkeypatch.setattr(payment_inbox, "clamscan_path", lambda: "")
    assert payment_inbox.scan_for_virus(target) is None
    assert payment_inbox.scan_for_virus(tmp_path / "gone.pdf") is True


def test_clamav_scans_where_defender_is_missing(tmp_path, monkeypatch):
    """On the Linux cloud node clamscan decides: exit 1 = threat, 0 = clean, anything else = unknown."""
    target = tmp_path / "factura.pdf"
    target.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(payment_inbox, "defender_path", lambda: "")
    monkeypatch.setattr(payment_inbox, "clamscan_path", lambda: "/usr/bin/clamscan")
    for code, verdict in ((1, True), (0, False), (2, None)):
        monkeypatch.setattr(payment_inbox.subprocess, "run", lambda args, **kw: calls.append(args) or subprocess.CompletedProcess(args, code, "", "db"))
        assert payment_inbox.scan_for_virus(target) is verdict
    assert calls[0][0] == "/usr/bin/clamscan" and calls[0][-1] == str(target)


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
        self.messages, self.documents, self.extractions, self.batches, self.mailboxes = {}, {}, {}, {}, {}
        self.stats: list[tuple[str, dict, str]] = []

    def install(self, monkeypatch) -> None:
        """Patch flow_store with this fake."""
        monkeypatch.setattr(flow_store, "save_processing_stats",
                            lambda conn, did, calls, product="autopilot": self.stats.extend((did, call, product) for call in calls))
        monkeypatch.setattr(flow_store, "load_mailbox_state", lambda conn, key: dict(self.mailboxes.get(key, {})))
        monkeypatch.setattr(flow_store, "save_mailbox_state", lambda conn, key, state: self.mailboxes.__setitem__(key, dict(state)))
        monkeypatch.setattr(flow_store, "message_seen", lambda conn, mid: mid in self.messages)
        monkeypatch.setattr(flow_store, "start_batch", self.start_batch)
        monkeypatch.setattr(flow_store, "close_batch", lambda conn, bid, status: self.batches.__setitem__(bid, status))
        monkeypatch.setattr(flow_store, "record_message", lambda conn, data: self.messages.setdefault(data["message_id"], dict(data)) and data["message_id"])
        monkeypatch.setattr(flow_store, "upsert_document", self.upsert)
        monkeypatch.setattr(flow_store, "set_document_status", lambda conn, did, status, reason=None: self.documents[did].update(status=status, reject_reason=reason))
        monkeypatch.setattr(flow_store, "save_extraction", lambda conn, did, data: self.extractions.__setitem__(did, data))
        monkeypatch.setattr(flow_store, "extraction_fields", lambda conn, did: dict(self.extractions.get(did, {})))

    def start_batch(self, conn, origin, product, label):
        """Open a batch and return its id."""
        batch_id = f"b{len(self.batches)}"
        self.batches[batch_id] = "open"
        return batch_id

    def upsert(self, conn, data):
        """Insert by hash; return (id, previous status)."""
        for did, doc in self.documents.items():
            if doc["sha256"] == data["sha256"]:
                doc["times_received"] += 1
                return did, doc["status"]
        did = f"d{len(self.documents)}"
        self.documents[did] = {"reject_reason": None, "times_received": 1, **data}
        return did, ""


def test_intake_rejects_and_extracts_into_the_shared_flow(tmp_path, monkeypatch, reconciliation_sql):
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
    assert any("Factura_F001-888.txt" in line for line in lines) and any("damaged file" in line for line in lines)
    assert any(line.startswith("✉ «Factura F001-888 y voucher»") and "3 attachment(s)" in line for line in lines)
    raw[13] = mail("Reenvío factura", attachments=(("Factura_F001-888.txt", b"FACTURA"),))
    raw[14] = mail("Copia de factura F001-888", attachments=(("DUPLICADO_Factura_F001-888.txt", b"FACTURA"),))
    monkeypatch.setattr(payment_inbox, "fetch_new", lambda state: [
        payment_inbox.parse_message("13", raw[13]), payment_inbox.parse_message("14", raw[14]),
    ])
    again, payments_again, _ = asyncio.run(documents_server.intake_email(object(), {"documents": {}}))
    assert payments_again is False
    assert "↺ Factura_F001-888.txt: already processed (factura · F001-888 · Andina SAC · 2,340.00 PEN · 03/11/2026)" in again
    assert any(line.startswith("↺ DUPLICADO_Factura_F001-888.txt: already processed") for line in again)
    assert len(flow.documents) == 3, "same bytes under another name must not create a second document row"
    assert flow.documents["d0"]["times_received"] == 3
    assert len(flow.extractions) == 2, "replayed or copied invoice bytes must not trigger another extraction"


def test_an_interrupted_pass_still_closes_its_batch(tmp_path, monkeypatch):
    """If extraction blows up mid-batch the batch is closed anyway (no batch left 'open' forever)."""
    flow = FakeFlow()
    flow.install(monkeypatch)
    raw = mail("Factura F001-1", attachments=(("Factura.txt", b"FACTURA"),))
    monkeypatch.setattr(payment_inbox, "fetch_new", lambda state: [payment_inbox.parse_message("20", raw)])
    monkeypatch.setattr(payment_inbox, "intake_folder", lambda: tmp_path / "intake")
    monkeypatch.setattr(payment_inbox, "scan_for_virus", lambda path: False)
    monkeypatch.setattr(documents_server, "_load", lambda name, key: {key: {}})
    monkeypatch.setattr(documents_server, "_save", lambda name, data: None)
    monkeypatch.setattr(documents_server, "save_ledger", lambda ledger: None)

    async def broken(path, doc_type, ledger):
        """Fail like a dropped Ignite API connection."""
        raise RuntimeError("connection reset")

    monkeypatch.setattr(documents_server, "process_file", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(documents_server.intake_email(object(), {"documents": {}}))
    assert list(flow.batches.values()) == ["processed"]
    assert flow.mailboxes == {}, "Gmail's durable cursor must not advance past a partially processed message"


def test_attachments_left_pending_are_retried_and_missing_copy_blocks(tmp_path, monkeypatch, reconciliation_sql):
    """Interrupted and failed direct extractions are retried; a missing local copy surfaces a flow error."""
    flow = FakeFlow()
    flow.install(monkeypatch)
    kept = tmp_path / "xAI_API_Invoice_2026-09.pdf"
    kept.write_bytes(b"%PDF-1.4")
    flow.documents = {"d1": {"sha256": "a", "file_name": kept.name, "status": "received"},
                      "d2": {"sha256": "b", "file_name": "gone.pdf", "status": "received"}}
    monkeypatch.setattr(flow_store, "stalled_documents", lambda conn, minutes, limit: [
        {"id": "d1", "file_name": kept.name, "local_path": str(kept)}, {"id": "d2", "file_name": "gone.pdf", "local_path": str(tmp_path / "gone.pdf")}])
    monkeypatch.setattr(documents_server, "save_ledger", lambda ledger: None)

    async def fake_process(path, doc_type, ledger):
        """Ignite API answer for the retried invoice."""
        return {"type": "factura", "via": "ignite", "template": "Invoice_Standard",
                "rows": [{"Numero_Factura": "EPK8-XXA4-D786", "Emisor": "X.AI LLC", "Importe_Total": "0.24", "Moneda": "USD"}]}

    monkeypatch.setattr(documents_server, "process_file", fake_process)
    with pytest.raises(documents_server.ToolError, match="retry incomplete"):
        asyncio.run(documents_server.retry_stalled(object(), {"documents": {}}))
    assert flow.documents["d1"]["status"] == "extracted" and flow.documents["d2"]["status"] == "failed"
    assert flow.extractions["d1"]["amount"] == 0.24


def test_flow_passes_never_overlap_and_a_waiting_call_gets_the_running_result(monkeypatch):
    """The watcher and a chat request share the server: the second call waits and also returns what the first pass did."""
    monkeypatch.setattr(documents_server, "_flow_lock", asyncio.Lock())
    monkeypatch.setitem(documents_server._last_flow, "text", "")
    running, peak, outputs = [0], [0], iter(["Payment flow:\n🧾 xAI_API_Invoice_2026-09.pdf", ""])

    async def fake_pass():
        """One slow pass that records how many run at once."""
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.05)
        running[0] -= 1
        return next(outputs)

    monkeypatch.setattr(documents_server, "payment_flow_pass", fake_pass)

    async def both():
        """The watcher pass starts first; the chat call arrives while it runs."""
        watcher = asyncio.create_task(documents_server.process_payment_inbox())
        await asyncio.sleep(0.01)
        chat = asyncio.create_task(documents_server.process_payment_inbox())
        return await watcher, await chat

    watcher_text, chat_text = asyncio.run(both())
    assert peak[0] == 1
    assert watcher_text.startswith("Payment flow") and "xAI_API_Invoice_2026-09.pdf" in chat_text and "while this call waited" in chat_text


class FakeConn:
    """Neon connection stand-in (the flow_store functions are faked)."""

    def close(self) -> None:
        """Nothing to close."""


def test_mailbox_cursor_lives_in_neon_and_seeds_from_the_local_file(tmp_path, monkeypatch):
    """The first pass after the move reads the desktop's old cursor once; from then on every node shares Neon's."""
    flow = FakeFlow()
    flow.install(monkeypatch)
    monkeypatch.setattr(documents_server, "_load", lambda name, key: {key: {"uidvalidity": "7", "last_uid": 40}})
    seen = []

    def fetch(state):
        """Record the cursor the pass started from and advance it."""
        seen.append(dict(state))
        state["last_uid"] = 41
        return []

    monkeypatch.setattr(payment_inbox, "fetch_new", fetch)
    asyncio.run(documents_server.intake_email(FakeConn(), {"documents": {}}))
    key = next(iter(flow.mailboxes))
    assert seen[0] == {"uidvalidity": "7", "last_uid": 40} and flow.mailboxes[key] == {"uidvalidity": "7", "last_uid": 41}
    monkeypatch.setattr(documents_server, "_load", lambda name, key: pytest.fail("the local cursor is only a one-time seed"))
    asyncio.run(documents_server.intake_email(FakeConn(), {"documents": {}}))
    assert seen[1]["last_uid"] == 41


def test_a_pass_yields_when_another_node_holds_the_lease(monkeypatch):
    """The desktop, the Container App and Cloud Run never run a pass at the same time (lease row in Neon)."""
    monkeypatch.setattr(documents_server, "open_flow", FakeConn)
    monkeypatch.setattr(flow_store, "acquire_lease", lambda conn, name, holder, seconds: False)
    monkeypatch.setattr(flow_store, "lease_holder", lambda conn, name: "ignite-autopilot:7")

    async def body(conn):
        """Must not run."""
        pytest.fail("the pass ran without the lease")

    monkeypatch.setattr(documents_server, "_flow_pass_body", body)
    assert "ignite-autopilot:7" in asyncio.run(documents_server.payment_flow_pass())
    taken, released = [], []
    monkeypatch.setattr(flow_store, "acquire_lease", lambda conn, name, holder, seconds: taken.append(seconds) or True)
    monkeypatch.setattr(flow_store, "release_lease", lambda conn, name, holder: released.append(holder))

    async def quick(conn):
        """One empty pass."""
        return ""

    monkeypatch.setattr(documents_server, "_flow_pass_body", quick)
    assert asyncio.run(documents_server.payment_flow_pass()) == "" and released == [documents_server.lease_holder_id()]
    assert taken[0] > documents_server.get_settings().max_tool_timeout_seconds, "the lease outlives the longest tool call"
    assert documents_server.lease_holder_id().endswith(":" + documents_server.PROCESS_TAG), "two containers named localhost with pid 10 differ"


def test_the_cloud_node_leaves_local_sources_to_the_pc(monkeypatch):
    """With the ERP on the PC's SQL Server, the cloud stores the extractions and says the PC reconciles; Neon sources stay readable."""
    monkeypatch.setenv("AUTOPILOT_FLOW_READS_LOCAL_SOURCES", "false")
    documents_server.get_settings.cache_clear()
    erp = {"id": "s1", "kind": "database", "location": "sqlserver:IgniteConciliacion.rpt.rpt_facturas_para_conciliar", "label": "", "role": "invoices"}
    neon = {"id": "s2", "kind": "database", "location": "neon:rpt_conciliacion.rpt_flow_documentos", "label": "", "role": "payments"}
    monkeypatch.setattr(flow_store, "list_sources", lambda conn: [erp, neon])
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: pytest.fail("the cloud must not reconcile without the ERP"))
    waiting = []
    monkeypatch.setattr(flow_store, "save_run", lambda conn, run, source_ids, matches: waiting.append((run, source_ids, matches)))
    text = asyncio.run(documents_server.reconcile_in_flow(FakeConn(), None, {"documents": {}}, language="en"))
    assert text.startswith("Reconciliation waits for your PC") and "rpt_facturas_para_conciliar" in text
    assert waiting[0][0]["status"] == "waiting" and waiting[0][1:] == (["s1", "s2"], [])
    assert documents_server.unreachable_sources([neon]) == []
    monkeypatch.setenv("AUTOPILOT_FLOW_READS_LOCAL_SOURCES", "true")
    documents_server.get_settings.cache_clear()
    assert documents_server.unreachable_sources([erp]) == []


def test_end_to_end_reconciliation_completes_batch_and_tracks_unusable_documents(tmp_path, monkeypatch, reconciliation_sql):
    """A batch-specific run waits for no remote work, matches available evidence, and records a receipt missing its amount."""
    source = {"id": "source-1", "kind": "database", "location": "neon:payments.bank", "label": "Bank", "role": "payments"}
    invoice_doc = {"id": "doc-invoice", "file_name": "invoice.txt", "doc_kind": "factura", "rows": [{
        "Numero_Factura": "FAC-2026-001", "Fecha_Factura": "01/11/2026", "Emisor": "Demo SAC", "Importe_Total": "1180.00",
        "Moneda": "PEN", "RFC_Emisor": "20123456789",
    }]}
    receipt_doc = {"id": "doc-receipt", "file_name": "receipt.txt", "doc_kind": "comprobante_pago", "rows": [{
        "Referencia_Pago": "PAGO-FAC-2026-001", "Monto_Total": "NO_ENCONTRADO",
    }]}
    payment = reconciliation.Payment(1180.0, reconciliation.parse_date("02/11/2026"), "FAC-2026-001 Demo SAC",
                                     "PAGO-FAC-2026-001", "egreso", "Bank [source]", currency="PEN")
    monkeypatch.setattr(flow_store, "list_sources", lambda conn: [source])
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: [invoice_doc, receipt_doc] if batch == "batch-1" else [])
    monkeypatch.setattr(documents_server, "read_source", lambda source, ledger: ([], [payment]))
    report = tmp_path / "reconciliation.xlsx"
    monkeypatch.setattr(documents_server, "default_report", lambda language="": report)
    runs, batches = [], []
    monkeypatch.setattr(flow_store, "matched_identities", lambda conn, invoices, payments: (
        {m["invoice_identity"] for _, _, matches, _ in runs for m in matches if m["outcome"] == "matched"} & set(invoices),
        {m["payment_identity"] for _, _, matches, _ in runs for m in matches if m["outcome"] == "matched"} & set(payments),
    ))
    monkeypatch.setattr(flow_store, "save_run", lambda conn, run, source_ids, matches, completed_document_ids=None:
                        runs.append((run, source_ids, matches, completed_document_ids)) or "run-1")
    monkeypatch.setattr(flow_store, "close_batch", lambda conn, batch_id, status: batches.append((batch_id, status)))

    summary = asyncio.run(documents_server.reconcile_in_flow(reconciliation_sql, "batch-1", {"documents": {}}, language="en"))

    assert "1 matched" in summary
    assert report.is_file()
    workbook = openpyxl.load_workbook(report)
    assert workbook.sheetnames[0] == documents_server.REPORT_TEXT["en"]["sheets"]["summary"]
    assert workbook[workbook.sheetnames[0]].freeze_panes == "A4"
    assert workbook[documents_server.REPORT_TEXT["en"]["sheets"]["matched"]].auto_filter.ref is not None
    run, source_ids, matches, completed_ids = runs[0]
    assert run["batch_id"] == "batch-1" and run["status"] == "done"
    assert source_ids == ["source-1"] and completed_ids == ["doc-invoice", "doc-receipt"]
    assert {item["outcome"] for item in matches} >= {"matched", "unusable"}
    assert any(item["outcome"] == "unusable" and "Monto_Total" in item["reasons"] for item in matches)
    assert batches == []
    assert "AUTOPILOT_AWAITING_APPROVAL=true" in summary and run["owner_proposal"]["approval_call"]
    workbook.close()

    # The supplier sends the same invoice as a new file in a subsequent batch.
    resent = {**invoice_doc, "id": "new-file-id", "file_name": "resent-invoice.pdf"}
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: [resent])
    monkeypatch.setattr(documents_server, "default_report", lambda language="": tmp_path / "resent.xlsx")
    summary = asyncio.run(documents_server.reconcile_in_flow(reconciliation_sql, "batch-2", {"documents": {}}, language="en"))
    assert "0 matched" in summary and "Already reconciled items skipped: 2." in summary
    assert runs[-1][2] == [] and runs[-1][3] == ["new-file-id"]


def test_batch_reconciliation_never_cross_matches_unregistered_invoice_to_live_rows(tmp_path, monkeypatch, reconciliation_sql):
    """A synthetic invoice outside the ERP cannot be matched to another registered invoice or bank movement."""
    source = {"id": "source-1", "kind": "database", "location": "neon:erp.invoices", "label": "ERP", "role": "invoices"}
    invoice_doc = {"id": "doc-invoice", "file_name": "test-invoice.txt", "doc_kind": "factura", "rows": [{
        "Numero_Factura": "FAC-TEST-900", "Emisor": "Demo SAC", "Fecha_Factura": "01/11/2026", "Importe_Total": "1180.00", "Moneda": "PEN",
    }]}
    receipt_doc = {"id": "doc-receipt", "file_name": "test-receipt.txt", "doc_kind": "comprobante_pago", "rows": [{
        "Referencia_Pago": "PAGO-FAC-TEST-900", "Monto_Total": "1180.00", "Fecha_Pago": "02/11/2026", "Moneda": "PEN",
    }]}
    registered_invoice = reconciliation.invoice_from_rows([{"Numero_Factura": "ERP-REAL-1", "Emisor": "Other SAC",
                                                             "Fecha_Factura": "01/11/2026", "Importe_Total": "1180.00", "Moneda": "PEN"}], "ERP [source]")
    unrelated_payment = reconciliation.Payment(1180.0, reconciliation.parse_date("02/11/2026"), "ERP-REAL-1", "ERP-REAL-1", "egreso", "Bank [source]")
    monkeypatch.setattr(flow_store, "list_sources", lambda conn: [source])
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: [invoice_doc, receipt_doc])
    monkeypatch.setattr(documents_server, "read_source", lambda source, ledger: ([registered_invoice], [unrelated_payment]))
    captured = {}

    def reconcile(invoices, payments, *args, **kwargs):
        """Capture only candidates passed to the matching algorithm."""
        captured["invoices"] = invoices
        captured["payments"] = payments
        return {"matched": [], "review": [], "pending": [], "unidentified": [], "bank_charges": [], "no_charge": []}

    monkeypatch.setattr(reconciliation, "reconcile", reconcile)
    monkeypatch.setattr(documents_server, "default_report", lambda language="": tmp_path / "report.xlsx")
    monkeypatch.setattr(documents_server, "write_report", lambda *args, **kwargs: args[1].write_bytes(b"draft"))
    monkeypatch.setattr(documents_server, "summarize", lambda *args, **kwargs: "No valid registered match.")
    monkeypatch.setattr(flow_store, "matched_identities", lambda *args: (set(), set()))
    runs = []
    monkeypatch.setattr(flow_store, "save_run", lambda conn, run, source_ids, matches, completed_document_ids=None:
                        runs.append((run, matches, completed_document_ids)) or "run-1")
    monkeypatch.setattr(flow_store, "close_batch", lambda *args: None)

    asyncio.run(documents_server.reconcile_in_flow(reconciliation_sql, "batch-test", {"documents": {}}))

    assert captured["invoices"] == []
    assert len(captured["payments"]) == 1 and captured["payments"][0].reference == "PAGO-FAC-TEST-900"
    assert {match["outcome"] for match in runs[0][1]} == {"not_in_registry"}
    items = runs[0][0]["owner_proposal"]["items"]
    assert [(item["outcome"], item["invoice_number"]) for item in items] == [("not_in_registry", "FAC-TEST-900")]
    assert runs[0][0]["status"] == "done" and runs[0][2] == ["doc-invoice", "doc-receipt"]


def test_blob_event_wait_reports_pending_or_terminal_failure(monkeypatch):
    """Event Grid documents stay out of reconciliation until extraction completes or the bounded wait expires."""
    states = [[{"id": "d1", "file_name": "invoice.pdf", "status": "failed", "event_status": "failed"}],
              [{"id": "d1", "file_name": "invoice.pdf", "status": "failed", "event_status": "dead_lettered"}]]
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: states.pop(0))
    monkeypatch.setattr(documents_server, "BLOB_EVENT_WAIT_SECONDS", 0)
    timeout = asyncio.run(documents_server.wait_for_blob_extractions(FakeConn(), "batch-1"))
    assert timeout["state"] == "timeout" and timeout["documents"][0]["file_name"] == "invoice.pdf"
    failed = asyncio.run(documents_server.wait_for_blob_extractions(FakeConn(), "batch-1"))
    assert failed["state"] == "failed"


def test_reconciliation_does_not_silently_ignore_a_registered_source_error(monkeypatch):
    """An unreadable source creates a visible waiting run instead of matching against incomplete data."""
    source = {"id": "source-1", "kind": "database", "location": "sqlserver:ERP.ap.invoices", "label": "ERP", "role": "invoices"}
    monkeypatch.setattr(flow_store, "list_sources", lambda conn: [source])
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: [])

    def unreadable(source, ledger):
        """Simulate a source connector failure after its registry record was loaded."""
        raise ValueError("source schema does not match")

    monkeypatch.setattr(documents_server, "read_source", unreadable)
    runs = []
    monkeypatch.setattr(flow_store, "save_run", lambda conn, run, source_ids, matches, completed_document_ids=None:
                        runs.append((run, source_ids)) or "run-1")
    result = asyncio.run(documents_server.reconcile_in_flow(FakeConn(), "batch-1", {"documents": {}}))
    assert result.startswith("Reconciliation on hold because registered sources could not be read")
    assert runs[0][0]["status"] == "waiting" and runs[0][0]["batch_id"] == "batch-1"
    assert runs[0][1] == ["source-1"]


def test_unusable_documents_are_terminal_and_complete_the_batch(monkeypatch, tmp_path):
    """An extracted but unusable receipt is recorded as a completed evaluation, not left waiting forever."""
    created = datetime(2026, 12, 14, 19, 40, tzinfo=timezone.utc)
    receipt = {"id": "doc-receipt", "file_name": "receipt.txt", "doc_kind": "comprobante_pago",
               "batch_id": "batch-1", "batch_created_at": created, "rows": [{"Monto_Total": "NO_ENCONTRADO"}]}
    monkeypatch.setattr(flow_store, "list_sources", lambda conn: [])
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: [receipt])
    monkeypatch.setattr(documents_server, "default_report", lambda language="": tmp_path / "report.xlsx")
    monkeypatch.setattr(documents_server, "write_report", lambda *args, **kwargs: args[1].write_bytes(b"draft"))
    runs = []
    monkeypatch.setattr(flow_store, "save_run", lambda conn, run, source_ids, matches, completed_document_ids=None:
                        runs.append((run, matches, completed_document_ids)) or "run-1")
    monkeypatch.setattr(flow_store, "close_batch", lambda *args: None)

    summary = asyncio.run(documents_server.reconcile_in_flow(FakeConn(), "batch-1", {"documents": {}}, language="en"))

    event = json.loads(summary.split("AUTOPILOT_DECISION_EVENT=")[1])
    assert event["batch_id"] == "batch-1" and event["started_at"] == created.isoformat()
    assert runs[0][0]["owner_proposal"]["started_at"] == event["started_at"]
    assert event["items"][0]["outcome"] == "unusable"
    assert "need extracted data" in summary and "Monto_Total" in runs[0][1][0]["reasons"]
    assert runs[0][0]["status"] == "done" and runs[0][2] == ["doc-receipt"]
    assert runs[0][1][0]["outcome"] == "unusable"


def test_invoice_pdf_and_ubl_are_one_pending_invoice_without_payment(monkeypatch, tmp_path, reconciliation_sql):
    """Complete invoice-only batches and keep one outcome for paired PDF and UBL inputs."""
    documents = [
        {"id": suffix, "file_name": f"invoice.{suffix}", "doc_kind": "factura",
         "rows": [{"Numero_Factura": "B001-123", "Importe_Total": "42.50", "Emisor": "Supplier",
                   "Fecha_Factura": "01/10/2025", "Moneda": "PEN"}]}
        for suffix in ("pdf", "xml")
    ]
    monkeypatch.setattr(flow_store, "list_sources", lambda conn: [])
    monkeypatch.setattr(flow_store, "pending_blob_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "incomplete_batch_documents", lambda conn, batch: [])
    monkeypatch.setattr(flow_store, "reconcilable_documents", lambda conn, batch: documents)
    monkeypatch.setattr(documents_server, "default_report", lambda language="": tmp_path / "report.xlsx")
    monkeypatch.setattr(documents_server, "write_report", lambda *args, **kwargs: args[1].write_bytes(b"draft"))
    monkeypatch.setattr(flow_store, "close_batch", lambda *args: None)
    runs = []
    monkeypatch.setattr(flow_store, "save_run", lambda conn, run, source_ids, matches, completed_document_ids=None:
                        runs.append((run, matches, completed_document_ids)) or "run-1")

    monkeypatch.setattr(flow_store, "matched_identities", lambda *args, **kwargs: (set(), set()))
    asyncio.run(documents_server.reconcile_in_flow(reconciliation_sql, "batch-1", {"documents": {}}))

    run, matches, evaluated = runs[0]
    assert run["status"] == "done" and run["pending"] == 1
    assert [(match["outcome"], match["invoice_document_id"]) for match in matches] == [("pending", "xml")]
    assert evaluated == ["pdf", "xml"]


def test_reconcile_pending_runs_only_for_new_documents_and_reports_once(monkeypatch):
    """The desktop watch reconciles what the cloud extracted; nothing new or an unchanged 'on hold' result stays silent."""
    monkeypatch.setattr(documents_server, "_flow_lock", asyncio.Lock())
    monkeypatch.setitem(documents_server._last_pending, "text", "")
    monkeypatch.setattr(documents_server, "open_flow", FakeConn)
    monkeypatch.setattr(documents_server, "load_ledger", lambda: {"documents": {}})
    monkeypatch.setattr(flow_store, "acquire_lease", lambda conn, name, holder, seconds: True)
    monkeypatch.setattr(flow_store, "release_lease", lambda conn, name, holder: None)
    pending = [False]
    monkeypatch.setattr(flow_store, "needs_reconciliation", lambda conn: pending[0])
    monkeypatch.setattr(flow_store, "pending_batch_id", lambda conn, preferred=None, ready_only=False: "batch-1")
    runs = []

    async def reconcile(conn, batch_id, ledger, allow_future=False, language=""):
        """Scripted reconciliation result."""
        runs.append(batch_id)
        return "Reconciliation on hold: missing invoices."

    monkeypatch.setattr(documents_server, "reconcile_in_flow", reconcile)
    assert asyncio.run(documents_server.reconcile_pending()) == "" and runs == []
    pending[0] = True
    assert asyncio.run(documents_server.reconcile_pending()) == "Reconciliation on hold: missing invoices."
    assert asyncio.run(documents_server.reconcile_pending()) == "" and runs == ["batch-1", "batch-1"]


def test_manual_reconcile_uses_latest_pending_batch_without_crossing_batches(monkeypatch):
    """A manual call without an id selects the latest pending batch and passes the id to the same flow logic."""
    monkeypatch.setattr(documents_server, "_flow_lock", asyncio.Lock())
    monkeypatch.setattr(documents_server, "open_flow", FakeConn)
    monkeypatch.setattr(documents_server, "load_ledger", lambda: {"documents": {}})
    monkeypatch.setattr(flow_store, "acquire_lease", lambda conn, name, holder, seconds: True)
    monkeypatch.setattr(flow_store, "release_lease", lambda conn, name, holder: None)
    monkeypatch.setattr(flow_store, "pending_batch_id", lambda conn, preferred=None: "batch-latest" if preferred is None else preferred)
    called = []

    async def reconcile(conn, batch_id, ledger, allow_future=False, language=""):
        """Capture the selected batch without writing to Neon."""
        called.append(batch_id)
        return "Reconciliation complete."

    monkeypatch.setattr(documents_server, "reconcile_in_flow", reconcile)
    assert asyncio.run(documents_server.reconcile_flow()) == "Reconciliation complete."
    assert called == ["batch-latest"]


class _Response:
    """httpx response stand-in."""

    def __init__(self, status: int, body: dict) -> None:
        """Keep the status and JSON body."""
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self) -> dict:
        """The JSON body."""
        return self._body


class _Client:
    """httpx.AsyncClient stand-in that answers every POST with one response."""

    def __init__(self, response: _Response) -> None:
        """Keep the scripted response."""
        self.response = response

    async def __aenter__(self):
        """Enter the client context."""
        return self

    async def __aexit__(self, *exc) -> None:
        """Leave the client context."""

    async def post(self, *args, **kwargs) -> _Response:
        """Answer the request."""
        return self.response


@pytest.mark.asyncio
async def test_gateway_authentication_survives_job_polling(tmp_path, monkeypatch):
    """Both requests must use the Ignite subscription and preserve the backend API key."""
    monkeypatch.setenv("IGNITE_API_URL", "https://gateway.example/ignite")
    monkeypatch.setenv("IGNITE_API_KEY", "backend-test")
    monkeypatch.setenv("AUTOPILOT_APIM_IGNITE_KEY", "subscription-test")
    monkeypatch.setattr(ignite_client, "POLL_INTERVAL_SECONDS", 0)
    paths = []

    def handle(request):
        """Simulate an asynchronous job through APIM."""
        paths.append(request.url.path)
        assert request.headers["X-API-Key"] == "backend-test"
        assert request.headers["Ocp-Apim-Subscription-Key"] == "subscription-test"
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": "test-job"})
        return httpx.Response(200, json={"status": "completed", "result": {"ok": True}})

    client = httpx.AsyncClient
    monkeypatch.setattr(ignite_client.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"synthetic")
    assert await ignite_client.extract(path, "Invoice_Standard") == {"ok": True}
    assert paths == ["/ignite/api/v1/extract", "/ignite/api/v1/jobs/test-job"]
    monkeypatch.delenv("AUTOPILOT_APIM_IGNITE_KEY")
    with pytest.raises(ignite_client.ToolError, match="subscription"):
        await ignite_client.extract(path, "Invoice_Standard")
    assert len(paths) == 2


def test_ignite_api_and_gemini_calls_are_recorded_with_tokens_and_durations(tmp_path, monkeypatch):
    """Inside a collector each call becomes a statistics row: Ignite API's metadata (provider, model, tokens, its own
    duration) and Gemini's usageMetadata (output = candidates + thoughts); an error is a row too; outside, nothing."""
    pdf = tmp_path / "Factura_F001-9.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setenv("IGNITE_API_URL", "https://ignite.example")
    monkeypatch.setenv("IGNITE_API_KEY", "k")
    monkeypatch.setenv("AUTOPILOT_APIM_IGNITE_KEY", "test-subscription")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    ignite_body = {"extracted_info": {"row_1": {"Importe_Total": {"value": "10"}}},
                   "metadata": {"llm_provider": "openai", "model_used": "gpt-4.1-mini", "duration_seconds": 2.5,
                                "tokens_consumed": {"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000}}}
    gemini_body = {"candidates": [{"content": {"parts": [{"text": "{\"tipo\": \"factura\"}"}]}}],
                   "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 20, "thoughtsTokenCount": 30, "totalTokenCount": 350}}
    responses = iter([_Response(200, ignite_body), _Response(200, gemini_body), _Response(500, {})])
    monkeypatch.setattr(ignite_client.httpx, "AsyncClient", lambda **kw: _Client(next(responses)))
    monkeypatch.setattr(vision.httpx, "AsyncClient", lambda **kw: _Client(next(responses)))

    async def scenario():
        """Three calls inside a collector, one outside."""
        with usage.collecting() as calls:
            await ignite_client.extract(pdf, "Invoice_Standard")
            await vision.classify(pdf, {"factura": "Factura"})
            with pytest.raises(Exception):
                await vision.generate(pdf, "x", step="complete")
        usage.record("extract", "ignite_api", usage.started())
        return calls

    ignite, gemini, failed = asyncio.run(scenario())
    assert ignite["service"] == "ignite_api" and ignite["model"] == "gpt-4.1-mini" and ignite["provider"] == "openai"
    assert (ignite["input_tokens"], ignite["output_tokens"], ignite["total_tokens"], ignite["service_duration_ms"]) == (900, 100, 1000, 2500)
    assert gemini["step"] == "classify" and (gemini["input_tokens"], gemini["output_tokens"], gemini["total_tokens"]) == (300, 50, 350)
    assert failed["status"] == "error" and failed["step"] == "complete" and failed["error"] == "HTTP 500"
    assert all(call["duration_ms"] >= 0 for call in (ignite, gemini, failed))


def test_flow_extract_saves_the_statistics_of_each_document(tmp_path, monkeypatch, reconciliation_sql):
    """Every call made while a document is extracted is stored for that document, even when the extraction fails."""
    flow = FakeFlow()
    flow.install(monkeypatch)
    flow.documents = {"d1": {"sha256": "a", "file_name": "f.pdf", "status": "received"}}
    pdf = tmp_path / "f.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(documents_server, "save_ledger", lambda ledger: None)

    async def fake_process(path, doc_type, ledger):
        """One Ignite API call recorded, then an invoice with totals."""
        usage.record("extract", "ignite_api", usage.started(), model="gpt-5-mini", input_tokens=10, output_tokens=5)
        return {"type": "factura", "via": "ignite", "template": "Invoice_Standard", "rows": [{"Numero_Factura": "F1", "Importe_Total": "5"}]}

    monkeypatch.setattr(documents_server, "process_file", fake_process)
    asyncio.run(documents_server.flow_extract(object(), pdf, "d1", {"documents": {}}))
    assert [(did, call["model"], call["total_tokens"], product) for did, call, product in flow.stats] == [("d1", "gpt-5-mini", 15, "autopilot")]

    async def broken(path, doc_type, ledger):
        """A Gemini call recorded before the failure."""
        usage.record("classify", "gemini", usage.started(), error="timeout")
        raise RuntimeError("connection reset")

    monkeypatch.setattr(documents_server, "process_file", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(documents_server.flow_extract(object(), pdf, "d1", {"documents": {}}))
    assert flow.stats[-1][1]["status"] == "error"


def test_file_metadata_categories_and_repeats():
    """Extension first, MIME prefix second; repeats of a hash are counted, never inserted again; the DDL keeps the stats table."""
    assert flow_store.media_category("Factura.PDF", "") == "pdf"
    assert flow_store.media_category("foto.jpeg", "") == "image"
    assert flow_store.media_category("clip", "video/mp4") == "video"
    assert flow_store.media_category("planilla.xlsx", "") == "spreadsheet"
    assert flow_store.media_category("x.bin", "application/octet-stream") == "other"
    ddl = flow_store.SCHEMA_SQL
    assert "create table if not exists ignite_flow.processing_stats" in ddl and "times_received" in ddl and "size_mb" in ddl


def test_upsert_document_copy_increments_hash_count_without_insert():
    """A copied attachment with an existing SHA-256 updates receipt metadata and does not insert another document."""
    class ExistingDocumentConnection:
        """Return one extracted row to exercise the duplicate-hash SQL path."""

        def __init__(self):
            """Capture statements issued by upsert_document."""
            self.statements = []

        def execute(self, query, params=None):
            """Simulate a found document and record its update statement."""
            statement = str(query)
            self.statements.append((statement, params))
            if statement.lstrip().lower().startswith("select"):
                return type("Result", (), {"fetchone": lambda self: {"id": "document-1", "status": "extracted"}})()
            return None

    conn = ExistingDocumentConnection()
    document_id, previous_status = flow_store.upsert_document(conn, {
        "sha256": "a" * 64, "file_name": "DUPLICADO_factura.txt", "mime_type": "text/plain",
        "size_bytes": 10, "origin": "email", "product": "autopilot", "message_id": "message-copy",
        "batch_id": "batch-copy", "local_path": "copy.txt", "status": "received",
    })
    assert (document_id, previous_status) == ("document-1", "extracted")
    assert len(conn.statements) == 2
    assert "where sha256 = %s" in conn.statements[0][0].lower()
    assert "times_received = times_received + 1" in conn.statements[1][0].lower()


def test_zero_total_invoices_are_listed_but_never_pending(reconciliation_sql):
    """A complete zero-total invoice has nothing to pay, unlike an incomplete extraction or an unpaid invoice."""
    zero = reconciliation.invoice_from_rows([{"Numero_Factura": "B54U-LKD2-D786", "Importe_Total": "0.00", "Subtotal": "0.00",
                                             "Moneda": "USD", "Emisor": "Supplier", "Fecha_Factura": "01/10/2025"}], "a")
    unknown = reconciliation.invoice_from_rows([{"Numero_Factura": "X-1", "Importe_Total": "", "Moneda": "USD"}], "b")
    due = reconciliation.invoice_from_rows([{"Numero_Factura": "EPK8-XXA4-D786", "Importe_Total": "0.24",
                                             "Moneda": "USD", "Emisor": "Supplier", "Fecha_Factura": "01/10/2025"}], "c")
    assert zero.amounts == [0.0] and not unknown.amounts
    result = reconciliation.reconcile([zero, due], [reconciliation.Payment(99.0, None, "otro", "", "ingreso", "banco")])
    assert result["no_charge"] == [zero] and result["pending"] == [due]
    assert documents_server.key_fields("factura", [{"Numero_Factura": "B54U", "Importe_Total": "0.00"}], "a")["amount"] == 0.0
    summary = documents_server.summarize(result, Path("r.xlsx"), language="en")
    assert "No amount due: B54U-LKD2-D786" in summary and "Pending: EPK8-XXA4-D786" in summary
    spanish = documents_server.summarize(result, Path("r.xlsx"), language="es")
    assert "Sin importe a pagar: B54U-LKD2-D786" in spanish and "Pendiente: EPK8-XXA4-D786" in spanish


def test_invoice_without_totals_is_completed_with_gemini(tmp_path, monkeypatch, reconciliation_sql):
    """When Ignite API returns an invoice with no readable total, Gemini re-reads it; its rows are kept only if they carry totals."""
    pdf = tmp_path / "factura.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    original = [{"Numero_Factura": "EPK8", "Importe_Total": "NO_ENCONTRADO"}]
    monkeypatch.setattr(documents_server.vision, "available", lambda: True)
    answers = iter([{"rows": [{"Numero_Factura": "EPK8", "Importe_Total": "0.24", "Moneda": "USD"}]}, {"rows": [{"Numero_Factura": "EPK8"}]}])

    async def fake_json(path, prompt, step="generate"):
        """Scripted Gemini answers."""
        assert "Invoice_Standard" not in prompt and "Numero_Factura" in prompt
        return next(answers)

    monkeypatch.setattr(documents_server.vision, "generate_json", fake_json)
    completed = asyncio.run(documents_server.complete_invoice(pdf, original))
    assert completed[0]["Importe_Total"] == "0.24"
    assert asyncio.run(documents_server.complete_invoice(pdf, original)) == original


def test_invoice_total_already_including_tax_is_not_taxed_twice(reconciliation_sql):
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
    assert "documents_sha256_key unique (sha256)" in ddl and "create or replace view ignite_flow.v_batch_summary" in ddl
    assert "create table if not exists ignite_flow.mailbox_state" in ddl and "create table if not exists ignite_flow.flow_leases" in ddl
    assert "check (status in ('done', 'failed', 'waiting'))" in ddl and "'unusable'" in ddl


def test_flow_runs_as_a_watcher_and_the_agent_knows_it():
    """The flow runs at the scheduled times (intake, then reconciliation) and on demand, never on a free-running interval;
    the cloud node never reads the PC's sources."""
    desktop = json.loads((APP_DIR / "config" / "mcp_servers.json").read_text(encoding="utf-8"))
    registry = desktop["servers"]["documents"]
    assert "process_payment_inbox" not in [w["tool"] for w in registry["watch"]] and "AUTOPILOT_DATABASE_URL" in registry["env"]
    assert desktop["schedules"]["payment_reconciliation"]["steps"] == ["documents__process_payment_inbox", "documents__reconcile_flow"]
    assert registry["tool_timeout_seconds"] >= 600, "several PDFs through Ignite API take longer than the default 5 minutes"
    cloud_servers = json.loads((APP_DIR / "config" / "mcp_servers.cloud.json").read_text(encoding="utf-8"))["servers"]
    cloud = cloud_servers["documents"]
    assert "watch" not in cloud and "AUTOPILOT_DATABASE_URL" in cloud["env"]
    assert cloud["env"]["AUTOPILOT_FLOW_READS_LOCAL_SOURCES"] == "false" and cloud["env"]["AUTOPILOT_SMTP_PASSWORD"] == "{secret:AUTOPILOT_SMTP_PASSWORD}"
    assert cloud_servers["email"]["env"]["AUTOPILOT_SMTP_PASSWORD"] == "{secret:AUTOPILOT_SMTP_PASSWORD}"
    prompt = (APP_DIR / "config" / "prompts" / "agent_system.md").read_text(encoding="utf-8")
    assert all(name in prompt for name in ("process_payment_inbox", "flow_status", "search_ignite_rag", "register_reconciliation_source"))
