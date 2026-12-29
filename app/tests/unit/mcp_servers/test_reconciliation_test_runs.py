"""Test-mode reconciliation auditing in Neon and idempotent Azure publication."""

import asyncio
import json
import logging
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from psycopg.rows import dict_row

from mcp_servers.business import documents, ignite_client
from mcp_servers.business.conciliacion_pagos import flow_store, reconciliation, reconciliation_mirror
from mcp_servers.business.conciliacion_pagos import tools as payment_tools
from mcp_servers.business.conciliacion_pagos.reconciliation import Invoice, Payment, reconcile, validate_invoices

from ..dbt_objects.neon_catalog import NeonCatalog, model_config, request_model

logger = logging.getLogger(__name__)


@pytest.mark.asyncio
async def test_warmup_once_per_active_run(monkeypatch):
    """Idle polling, disabled mirrors and nested batch processing should never trigger extra logins."""
    wake = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_wake_database", wake)
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: False)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: False)
    async with reconciliation_mirror.readiness_scope():
        reconciliation_mirror.start_warmup()
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    async with reconciliation_mirror.readiness_scope():
        await reconciliation_mirror.wait_for_warmup()
    wake.assert_not_called()
    for expected in (1, 2):
        async with reconciliation_mirror.readiness_scope():
            reconciliation_mirror.start_warmup()
            await asyncio.sleep(0)
            async with reconciliation_mirror.readiness_scope():
                reconciliation_mirror.start_warmup()
                await reconciliation_mirror.wait_for_warmup()
            assert wake.call_count == expected


def test_warmup_retries_cold_database_and_closes_connection(monkeypatch):
    """A temporary driver error can occur while the serverless database resumes."""
    driver, connection = Mock(), Mock()
    driver.Error = OSError
    driver.connect.side_effect = [OSError("HY000", "resuming"), connection]
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", driver)
    monkeypatch.setenv(reconciliation_mirror.AZURE_SQL_ENV, "sample")
    monkeypatch.setattr(reconciliation_mirror, "_azure_dbt_credentials", lambda: {"DBT_ENV_SECRET_AZURE_MIRROR_TOKEN": "test"})
    monkeypatch.setattr(reconciliation_mirror.time, "sleep", Mock())
    reconciliation_mirror._wake_database()
    assert driver.connect.call_count == 2
    connection.close.assert_called_once_with()
    connection.execute.assert_not_called()


def register_voters(db):
    """Bind two synthetic users and an alternate alias for the first user."""
    db.execute("""insert into ignite_flow.approval_identities(alias,person_id,approval_level)
                  values ('owner',gen_random_uuid(),'finance'), ('reviewer',gen_random_uuid(),'finance'),
                         ('other_level',gen_random_uuid(),'audit')""")
    db.execute("""insert into ignite_flow.approval_identities(alias,person_id,approval_level)
                  select 'owner_alias', person_id, approval_level from ignite_flow.approval_identities where alias='owner'""")


def test_decision_reference_is_stable_and_run_specific():
    """A later decision uses the same public reference without exposing the approval token."""
    def reference(state, run_id):
        """Extract the public reference from a business event."""
        event = payment_tools.decision_event(state, "es", [], run_id=run_id)
        return json.loads(event.split("=", 1)[1])["process_hash"]

    run_id = str(uuid.uuid4())
    pending = reference("pending", run_id)
    assert pending == reference("approved", run_id) == reference("rejected", run_id)
    assert pending != reference("pending", str(uuid.uuid4()))


def test_unreadable_invoice_is_tracked(monkeypatch):
    """An invoice with no usable extraction must remain visible as a data issue."""
    execute = Mock(return_value=[{"idx": 0, "unreadable": True}])
    monkeypatch.setattr(reconciliation, "_execute_dbt", execute)
    missing = []
    assert payment_tools.ledger_invoices([{"type": "factura", "name": "invoice.pdf"}], missing) == []
    assert missing == ["invoice.pdf"]
    execute.assert_called_once_with("invoice_amounts", {"extractions": [
        {"idx": 0, "rows": [], "require_line_items": False}
    ]}, None)


def test_dbt_attention_survives_proposal_storage(monkeypatch):
    """Carry the model's review flag through the stored business fields."""
    invoice = reconciliation.Invoice("F-123", None, "", "", "", "PEN", [42], "invoice.pdf")
    payment = reconciliation.Payment(42, None, "", "", "egreso", "bank")
    execute = Mock(return_value=[{"outcome": "review", "invoice_index": 0, "payment_index": 0,
                                  "score": 50, "reasons": [], "needs_attention": True}])
    monkeypatch.setattr(reconciliation, "_execute_dbt", execute)
    result = reconciliation.reconcile([invoice], [payment])
    assert execute.call_args.args[0] == "match"
    items = payment_tools.decision_items(payment_tools.reconciliation_test_outcomes(result))
    assert items[0]["needs_attention"] is True


def test_empty_extraction_through_dbt(reconciliation_sql):
    """An empty extraction keeps its position beside a readable zero-total document."""
    missing, zero = reconciliation.invoices_from_extractions([
        ([], "empty.pdf", False), ([{"Importe_Total": "0.00"}], "zero.pdf", False)
    ])
    assert missing is None and zero.amounts == [0.0]


def test_partial_completion_notice():
    """A successful match alone cannot confirm downstream steps."""
    notice = payment_tools.reconciliation_notice
    assert notice("en", "completed", "run", True) == ""
    assert notice("es", "not_applicable", "run", True) == ""
    assert "automated review" in notice("en", "error", "run", True)
    assert "saving the results" in notice("en", "completed", "", False)
    assert "actualización del panel" in notice("es", "completed", "run", False)
    assert "AUTOPILOT_RECONCILIATION_STATUS=partial" in notice("en", "disabled", "run", True)


@pytest.mark.asyncio
async def test_retry_only_transient_advisory_errors(monkeypatch):
    """Retry one transient call and leave configuration failures alone."""
    review = Mock(side_effect=[{"status": "error", "error": "APITimeoutError"}, {"status": "completed"}, {"status": "disabled"}])
    monkeypatch.setattr(payment_tools.foundry_reconciliation, "review_candidates", review)
    assert (await payment_tools.review_with_retry([{}]))["status"] == "completed"
    assert (await payment_tools.review_with_retry([{}]))["status"] == "disabled"
    assert review.call_count == 3


def test_audit_preserves_a_formatted_invoice_number(monkeypatch):
    """Whitespace around an invoice separator cannot trigger personal-ID redaction."""
    invoice = Invoice("F004 - 00006392", datetime(2025, 10, 3).date(), "Supplier", "", "", "PEN", [50], "invoice.pdf")
    rows = [
        {"outcome": "pending", "invoice_index": 0, "payment_index": None},
    ]
    monkeypatch.setattr(reconciliation, "_execute_dbt", Mock(return_value=rows))
    result = reconcile([invoice], [])
    result["unusable"] = []
    assert payment_tools.reconciliation_test_outcomes(result)[0]["invoice_number"] == "F004-00006392"


@pytest.fixture
def cached_inputs(tmp_path, monkeypatch):
    """Create local fixtures with a cached invoice and make any Ignite API call fail."""
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(tmp_path))
    invoice = tmp_path / "invoice.pdf"
    invoice.write_bytes(b"synthetic invoice")
    payments = tmp_path / "payments.csv"
    payments.write_text("Date,Amount,Reference,Currency\n2025-10-02,-100.00,F001-123,PEN\n", encoding="utf-8")
    digest = documents.file_hash(invoice)
    ledger = {"documents": {digest: {"name": invoice.name, "type": "factura", "template": "Invoice_Standard",
                                      "sha": digest, "rows": [{
                                          "Numero_Factura": "F001-123", "Fecha_Factura": "01/10/2025",
                                          "Emisor": "Supplier", "Moneda": "PEN", "Descripcion": "Service",
                                          "Cantidad": "1", "Precio_Unitario": "100.00", "Importe_Total": "100.00",
                                      }]}}}
    monkeypatch.setattr(documents, "load_ledger", Mock(return_value=ledger))
    monkeypatch.setattr(documents, "save_ledger", Mock(side_effect=AssertionError("Test touched the live ledger")))
    monkeypatch.setattr(ignite_client, "extract", Mock(side_effect=AssertionError("Test uploaded to Ignite")))
    return {"invoices": [str(invoice)], "payments": [str(payments)], "output_path": str(tmp_path / "report.xlsx"),
            "test_label": "Invoice smoke test", "language": "en"}


@pytest.fixture
def test_inputs(cached_inputs, monkeypatch):
    """Use fixed model rows for tests that do not require PostgreSQL."""
    rows = [
        {"outcome": "matched", "invoice_index": 0, "payment_index": 0,
         "score": 90, "reasons": ["amount", "invoice number", "date"], "confidence": "high"},
    ]
    invoice_evidence = [{"idx": 0, "amounts": [100.0], "lines": 1, "missing_required_fields": False}]
    monkeypatch.setattr(reconciliation, "_execute_dbt", Mock(side_effect=[invoice_evidence, rows]))
    return cached_inputs


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["", "test"])
async def test_duplicate_models_block_extraction(test_inputs, monkeypatch, tmp_path, label):
    """Catch duplicate model files before making another paid extraction."""
    for layer in ("staging", "business/staging"):
        folder = tmp_path / "models" / layer
        folder.mkdir(parents=True)
        (folder / "duplicate.sql").write_text("select 1", encoding="utf-8")
    monkeypatch.setattr(reconciliation, "DBT_PROJECT", tmp_path)
    monkeypatch.setattr(flow_store, "start_reconciliation_test", Mock(return_value={}))
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", Mock())
    process = Mock()
    monkeypatch.setattr(documents, "process_file", process)
    with pytest.raises(ToolError, match="AUTOPILOT_DBT_UNAVAILABLE=true"):
        await payment_tools.reconcile_payments(**{**test_inputs, "language": "es", "test_label": label})
    process.assert_not_called()


@pytest.mark.asyncio
async def test_reconciliation_test_waits_for_approval_before_excel_release(test_inputs, monkeypatch):
    """A proposal is saved in Neon, wakes Azure SQL, and does not publish before the owner approves."""
    calls = Mock()
    calls.start.return_value = {"status": "waiting"}
    monkeypatch.setattr(reconciliation_mirror, "start_warmup", calls.warmup)
    history = Mock(side_effect=AssertionError("Synthetic test tried to read operational history"))
    monkeypatch.setattr(payment_tools.foundry_reconciliation, "attach_neon_history", history)
    Path(test_inputs["payments"][0]).write_text(
        "Date,Amount,Reference,Currency\n2025-10-02,-90.00,TEST-F001-124,PEN\n"
        "2025-10-02,-100.00,TEST-F001-123,PEN\n2025-10-02,-11.00,TEST-F001-1234,PEN\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(flow_store, "start_reconciliation_test", calls.start)
    monkeypatch.setattr(flow_store, "stage_reconciliation_test", calls.stage)
    monkeypatch.setattr(payment_tools, "mirror_reconciliation_test", calls.mirror)

    summary = await payment_tools.reconcile_payments(**test_inputs)

    history.assert_not_called()
    calls.warmup.assert_called_once_with()
    calls.mirror.assert_not_called()
    assert [call[0] for call in calls.mock_calls] == ["start", "warmup", "stage"]
    run_id = calls.start.call_args.args[0]
    assert calls.stage.call_args.args[0] == run_id
    assert [row["outcome"] for row in calls.stage.call_args.args[1]] == ["matched"]
    assert calls.stage.call_args.args[1][0]["payment_reference"] == "TEST-F001-123"
    assert len(reconciliation._execute_dbt.call_args.args[1]["payments"]) == 1
    assert calls.stage.call_args.args[2] == [{
        "sha256": documents.file_hash(Path(test_inputs["invoices"][0])),
        "invoice_number": "F001-123",
        "file_name": "invoice.pdf",
        "source": "local_ledger_cache",
        "document_id": None,
        "autopilot_extraction_id": None,
        "ignite_extraction_id": None,
    }]
    assert calls.stage.call_args.args[3] == test_inputs["output_path"]
    assert "waiting for your approval" in summary and "AUTOPILOT_AWAITING_APPROVAL=true" in summary
    assert "dashboard update is pending" not in summary.split("AUTOPILOT_", 1)[0]
    assert test_inputs["output_path"] not in summary.split("AUTOPILOT_", 1)[0]


@pytest.mark.asyncio
async def test_owner_approval_releases_the_report_then_the_dashboard(monkeypatch, tmp_path):
    """Approval finishes the Neon row and then publishes. Rejection publishes nothing."""
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(tmp_path))
    path = tmp_path / "proposal.xlsx"
    path.write_bytes(b"proposal")
    staged = {"approval_call": "vote", "report_path": str(path), "outcomes": [{"outcome": "matched"}], "invoice_inputs": [],
              "artifact": {"sha256": documents.file_hash(path)}}
    finish = Mock()
    reject = Mock(return_value=True)
    mirror = Mock(return_value=True)
    monkeypatch.setattr(flow_store, "staged_reconciliation_test", Mock(return_value=staged))
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", finish)
    monkeypatch.setattr(flow_store, "reject_staged_reconciliation_test", reject)
    monkeypatch.setattr(payment_tools, "mirror_reconciliation_test", mirror)

    approved = await payment_tools.approve_reconciliation_test(
        run_id, "approve", "The four invoices match.", call_id="vote", language="en",
    )

    finish.assert_called_once_with(run_id, "completed", staged["outcomes"], invoice_inputs=[], report_path=staged["report_path"],
                                   actor="desktop", reason="The four invoices match.", call_id="vote")
    mirror.assert_called_once_with(run_id)
    assert str(path) in approved and "AUTOPILOT_AZURE_MIRROR=confirmed" in approved
    path.write_bytes(b"changed")
    with pytest.raises(ToolError, match="not ready"):
        await payment_tools.approve_reconciliation_test(run_id, "approve", "Verified", call_id="vote", language="en")
    finish.assert_called_once()

    mirror.reset_mock()
    rejected = await payment_tools.approve_reconciliation_test(
        run_id, "reject", "Hold this proposal.", call_id="vote", language="es",
    )

    reject.assert_called_once()
    mirror.assert_not_called()
    finish.assert_called_once()
    assert "Rechazado" in rejected and "reports/proposal.xlsx" not in rejected


@pytest.mark.asyncio
async def test_test_fixture_records_only_its_ignite_extraction(test_inputs, monkeypatch):
    """Verified fixture rows retain their source ID without acquiring shared-flow IDs."""
    ledger = documents.load_ledger()
    cached = ledger["documents"].popitem()[1]
    extraction_id = "d82458ff-77ca-4748-a590-28f7e798fea2"
    monkeypatch.setattr(flow_store, "cached_invoice", Mock(return_value={
        "rows": cached["rows"], "source": "test_fixture_cache", "ignite_extraction_id": extraction_id,
    }))
    monkeypatch.setattr(flow_store, "start_reconciliation_test", Mock(return_value={"status": "waiting"}))
    stage = Mock()
    monkeypatch.setattr(flow_store, "stage_reconciliation_test", stage)
    monkeypatch.setattr(payment_tools, "mirror_reconciliation_test", Mock(return_value=False))

    await payment_tools.reconcile_payments(**test_inputs)

    source, = stage.call_args.args[2]
    assert source["source"] == "test_fixture_cache"
    assert source["ignite_extraction_id"] == extraction_id
    assert source["document_id"] is None and source["autopilot_extraction_id"] is None


@pytest.mark.asyncio
async def test_reconciliation_status_exposes_provenance_only_for_an_explicit_test(monkeypatch):
    """Specific test reads expose saved input provenance and keep legacy provenance unknown."""
    run_id = "185b569a-e99c-4e74-8960-63808e68a9e3"
    inputs = [{"source": "shared_flow_cache", "document_id": "3a9e0afd-a63c-4905-ad62-d95d90eb3b0f"}]
    connection = Mock()
    history = Mock(side_effect=[
        [{"is_test": True, "report_path": "reports/test.xlsx", "invoice_inputs": inputs}],
        [{"is_test": True, "report_path": "reports/test.xlsx", "invoice_inputs": None}],
        [{"is_test": True, "report_path": "reports/test.xlsx", "invoice_inputs": None}],
    ])
    monkeypatch.setattr(payment_tools, "open_flow", Mock(return_value=connection))
    monkeypatch.setattr(flow_store, "reconciliation_history", history)

    assert json.loads(await payment_tools.reconciliation_status(run_id))[0]["invoice_inputs"] == inputs
    assert json.loads(await payment_tools.reconciliation_status(run_id))[0]["invoice_inputs"] is None
    assert "invoice_inputs" not in json.loads(await payment_tools.reconciliation_status())[0]
    assert connection.close.call_count == 3


@pytest.mark.asyncio
async def test_status_distinguishes_payment_and_dashboard(monkeypatch):
    """A reporting delay does not make the four matched invoices unpaid."""
    row = dict(is_test=True, matched=4, pending=0, review=0, unidentified=0, status="done",
               report_ready=True, azure_mirror_pending=True, report_path="report.xlsx")
    monkeypatch.setattr(payment_tools, "open_flow", Mock(return_value=Mock()))
    monkeypatch.setattr(flow_store, "reconciliation_history", Mock(return_value=[row.copy()]))
    result = json.loads(await payment_tools.reconciliation_status(language="es"))[0]
    assert result["azure_mirror_pending"] and result["matched"] == 4
    message = result["message"]
    assert "conciliadas: 4" in message and "Pendientes de pago: 0" in message
    assert "Excel" in message and "Falta actualizar el panel" in message
    assert all(term not in message for term in ("Neon", "Azure", "AUTOPILOT_", "pyodbc"))
    row["azure_mirror_pending"] = False
    assert "dashboard update was confirmed" in payment_tools.reconciliation_message(row, "en")
    row["report_ready"] = False
    assert "not ready" in payment_tools.reconciliation_message(row, "en")
    row["status"] = "failed"
    assert "did not finish" in payment_tools.reconciliation_message(row, "en")


@pytest.mark.asyncio
async def test_retry_validates_saved_test_before_publishing(monkeypatch):
    """Block live and incomplete records, then verify the localized retry result."""
    run_id = "185b569a-e99c-4e74-8960-63808e68a9e3"
    retry = payment_tools.retry_reconciliation_test_mirror
    monkeypatch.setattr(flow_store, "connect", MagicMock())
    history = Mock(return_value=[{"is_test": False}])
    monkeypatch.setattr(flow_store, "reconciliation_history", history)
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    refresh = Mock()
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", refresh)
    monkeypatch.setattr(reconciliation_mirror, "publish_test_run", Mock(side_effect=[False, True]))
    with pytest.raises(ToolError, match="No encontramos"):
        await retry(run_id, "es")
    history.return_value = [{"is_test": True, "status": "waiting"}]
    with pytest.raises(ToolError, match="still pending"):
        await retry(run_id, "en")
    refresh.assert_not_called()
    history.return_value = [{"is_test": True, "status": "done", "report_ready": True}]
    with pytest.raises(ToolError, match="No se pudo confirmar"):
        await retry(run_id, "es")
    assert "Panel actualizado" in await retry(run_id, "es")


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [True, False])
async def test_reconciliation_test_refuses_a_fresh_shared_extraction(test_inputs, monkeypatch, refresh):
    """A requested refresh or cache miss records a Neon failure without uploading a file."""
    start = Mock(return_value={"status": "waiting"})
    finish = Mock()
    monkeypatch.setattr(flow_store, "start_reconciliation_test", start)
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", finish)

    message = "cannot refresh documents" if refresh else "has no cached extraction"
    if not refresh:
        Path(test_inputs["invoices"][0]).write_bytes(b"uncached synthetic invoice")
    with pytest.raises(ToolError, match=message):
        await payment_tools.reconcile_payments(**test_inputs, refresh_extractions=refresh)

    finish.assert_called_once_with(start.call_args.args[0], "failed", [], "ToolError")
    ignite_client.extract.assert_not_called()


@pytest.mark.asyncio
async def test_reconciliation_test_does_not_publish_after_neon_write_failure(test_inputs, monkeypatch):
    """A failed outcomes update returns an incomplete error and leaves Azure untouched."""
    monkeypatch.setattr(flow_store, "start_reconciliation_test", Mock(return_value={"status": "waiting"}))
    monkeypatch.setattr(flow_store, "stage_reconciliation_test", Mock(side_effect=psycopg.OperationalError))
    mirror = Mock()
    monkeypatch.setattr(payment_tools, "mirror_reconciliation_test", mirror)

    with pytest.raises(ToolError, match="could not confirm that your test results were saved"):
        await payment_tools.reconcile_payments(**test_inputs)

    mirror.assert_not_called()


@pytest.mark.asyncio
async def test_failed_export_never_queues_or_mirrors_a_saved_test(test_inputs, monkeypatch):
    """Existing report files leave a failed attempt that can retry the same ID."""
    Path(test_inputs["output_path"]).write_bytes(b"keep this report")
    events = Mock()
    events.start.return_value = {"status": "waiting"}
    monkeypatch.setattr(flow_store, "start_reconciliation_test", events.start)
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", events.finish)
    monkeypatch.setattr(payment_tools, "mirror_reconciliation_test", events.mirror)

    with pytest.raises(ToolError, match="Test reference"):
        await payment_tools.reconcile_payments(**test_inputs)

    assert [call[0] for call in events.mock_calls] == ["start", "finish"]
    assert events.finish.call_args.args[1:] == ("failed", [], "ToolError")
    assert Path(test_inputs["output_path"]).read_bytes() == b"keep this report"


def test_azure_retry_acknowledges_only_after_commit(monkeypatch):
    """The same run ID is retried if commit succeeds but Neon acknowledgment fails."""
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    run = {"id": run_id, "finished_at": datetime(2025, 10, 3),
           "matched": 1, "review": 0, "pending": 0, "unidentified": 0, "mirror_version": 1, "outcomes": [{"outcome": "matched"}]}
    events = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", events.dbt)
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", Mock())
    neon = Mock()
    neon.execute.side_effect = [Mock(**{"fetchall.return_value": [run]}), Mock(), psycopg.OperationalError(),
                                Mock(**{"fetchall.return_value": [run]}), Mock(), Mock(rowcount=1)]
    events.attach_mock(neon.execute, "neon")

    assert reconciliation_mirror.publish_test_run(neon, run_id) is False
    assert reconciliation_mirror.publish_test_run(neon, run_id) is True
    assert [call[0] for call in events.mock_calls] == ["neon", "neon", "dbt", "neon"] * 2
    first, second = events.dbt.call_args_list
    assert first == second
    stage, data = first.args
    assert stage == "runs" and json.loads(data)[0]["is_test"] is True


def test_azure_mirror_uses_container_managed_identity(monkeypatch):
    """The hosted MCP node requests the SQL token with its assigned identity."""
    monkeypatch.setenv(reconciliation_mirror.MANAGED_IDENTITY_ENDPOINT_ENV, "https://identity.example/")
    monkeypatch.setenv(reconciliation_mirror.MANAGED_IDENTITY_CLIENT_ENV, "container-client-id")
    monkeypatch.setenv(reconciliation_mirror.AZURE_SQL_ENV,
                       "Driver={ODBC Driver 18 for SQL Server};Server=tcp:sql.example,1433;Database=test;Encrypt=yes")
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=factory.return_value)
    factory.return_value.__exit__ = Mock(return_value=False)
    factory.return_value.get_token.return_value.token = "sample-token"
    monkeypatch.setattr(reconciliation_mirror, "ManagedIdentityCredential", factory)
    cli = Mock()
    monkeypatch.setattr(reconciliation_mirror, "AzureCliCredential", cli)
    env = reconciliation_mirror._azure_dbt_credentials()
    assert env["DBT_ENV_SECRET_AZURE_MIRROR_TOKEN"] == "sample-token"
    assert env["DBT_AZURE_MIRROR_SERVER"] == "sql.example"
    factory.assert_called_once_with(client_id="container-client-id")
    factory.return_value.get_token.assert_called_once_with(reconciliation_mirror.TOKEN_SCOPE)
    cli.assert_not_called()


def test_invoice_extractions_are_sent_to_one_dbt_operation(monkeypatch):
    """The parent and item snapshots are handed to the same Azure dbt transaction."""
    publish = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    neon = Mock()
    payload = '{"extractions": [], "items": []}'
    neon.execute.return_value.fetchone.return_value = {"payload": payload, "missing_inputs": 0}

    run_id = str(uuid.uuid4())
    reconciliation_mirror.publish_invoice_extractions(neon, run_id)
    assert neon.execute.call_args.args[1] == (run_id,)

    publish.assert_called_once_with("invoices", payload)


def temporary_exports(db, keys):
    """Redirect the two configured export roles to per-connection PostgreSQL fixtures."""
    views = flow_store._runtime_views()
    header = views["invoice_export"]
    item = views["item_export"]
    aliases = {relation: "pg_temp." + relation.split(".")[1] for relation in (header, item)}
    db.execute(f"create temporary table {aliases[header]} (extraction_id uuid, payload text)")
    db.execute(f"create temporary table {aliases[item]} (extraction_id uuid, item_number int, fields jsonb)")
    for key in keys:
        db.execute(f"insert into {aliases[header]} values (%s, %s)", (key, json.dumps({"id": key})))
        db.execute(f"insert into {aliases[item]} values (%s, 1)", (key,))

    def execute(query, args=None):
        """Resolve only the export relations and preserve bound arguments."""
        for relation, temporary in aliases.items():
            query = query.replace(relation, temporary)
        return db.execute(query, args)

    return Mock(wraps=db, execute=execute)


def test_named_run_excludes_unrelated_invoices_and_items(reconciliation_dsn, monkeypatch):
    """Exercise the real projection query with two invoices and only one approved link.

    Raises:
        psycopg.Error: The disposable PostgreSQL fixture could not execute the query.
    """
    run_id, selected, other = (str(uuid.uuid4()) for _ in range(3))
    publish = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as db:
        try:
            flow_store.ensure_schema(db)
            monkeypatch.setattr(flow_store, "connect", lambda: nullcontext(db))
            neon = temporary_exports(db, (selected, other))
            flow_store.start_reconciliation_test(run_id, "Scoped", [], "hash")
            inputs = [{"ignite_extraction_id": selected}]
            register_voters(db)
            token = flow_store.stage_reconciliation_test(run_id, [], inputs, "report.xlsx")
            assert flow_store.finish_reconciliation_test(run_id, "completed", [], actor="reviewer", reason="Checked",
                                                         call_id=token, report_path="report.xlsx") == "confirming"
            token = flow_store.staged_reconciliation_test(run_id)["approval_call"]
            reconciliation_mirror.publish_invoice_extractions(neon, run_id)
            publish.assert_not_called()
            flow_store.finish_reconciliation_test(run_id, "completed", [], actor="owner", invoice_inputs=inputs, call_id=token,
                                                  report_path="report.xlsx", reason="Checked")
            reconciliation_mirror.publish_invoice_extractions(neon, run_id)
            reconciliation_mirror.publish_invoice_extractions(neon, str(uuid.uuid4()))
            publish.assert_called_once()
            payload = json.loads(publish.call_args.args[1])
            assert payload == {"extractions": [{"id": selected, "item_count": 1}], "items": [{"extraction_id": selected, "item_number": 1, "fields": None}]}
        finally:
            db.rollback()


def test_cached_invoice_without_extraction_id_still_publishes_items(reconciliation_dsn, monkeypatch):
    """A cache-only test keeps its invoice items in Azure even when the saved IDs are empty.

    Raises:
        psycopg.Error: The disposable PostgreSQL fixture could not execute the query.
    """
    run_id, extraction_id, document_id = (str(uuid.uuid4()) for _ in range(3))
    publish = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as db:
        try:
            flow_store.ensure_schema(db)
            neon = temporary_exports(db, (extraction_id,))
            db.execute(
                """insert into ignite_flow.documents
                       (id, sha256, file_name, origin, product, status)
                   values (%s, %s, %s, 'manual', 'autopilot', 'extracted')""",
                (document_id, "ignite:" + extraction_id, "cached-invoice.pdf"),
            )
            flow_store.save_extraction(db, document_id, {
                "ignite_extraction_id": extraction_id, "template": "Invoice_Standard",
                "doc_kind": "factura", "doc_number": "RZR-2026-904", "rows": [{"Descripcion": "Chair"}],
            })
            monkeypatch.setattr(flow_store, "connect", lambda: nullcontext(db))
            flow_store.start_reconciliation_test(run_id, "Cached", [], "hash")
            inputs = [{"sha256": "71f7d99bad963ed5b25082b6a53474635a751c12948c8658b832a8fc76887446",
                       "invoice_number": "RZR-2026-904", "ignite_extraction_id": None}]
            register_voters(db)
            outcomes = [{"outcome": "matched", "invoice_number": "RZR-2026-904", "score": 100}]
            payment_tools.record_foundry_outcomes(outcomes, {
                "status": "completed", "agent": "advisor", "recommendations": [
                    {"case_id": "matched-1", "recommendation": "suggested_match", "confidence": 0.85}]})
            token = flow_store.stage_reconciliation_test(run_id, outcomes, inputs, "report.xlsx")
            flow_store.finish_reconciliation_test(run_id, "completed", [], actor="reviewer", reason="Checked",
                                                  call_id=token, report_path="report.xlsx")
            token = flow_store.staged_reconciliation_test(run_id)["approval_call"]
            flow_store.finish_reconciliation_test(run_id, "completed", outcomes, actor="owner", invoice_inputs=inputs,
                                                  call_id=token, report_path="report.xlsx", reason="Checked")
            saved = flow_store.reconciliation_history(db, run_id, 1)[0]
            assert saved["foundry_results"] == [outcomes[0]["foundry"]]
            assert saved["azure_mirror_pending"] and not saved["review_cases"]
            reconciliation_mirror.publish_invoice_extractions(neon, run_id)
            publish.assert_called_once()
            payload = json.loads(publish.call_args.args[1])
            assert payload == {"extractions": [{"id": extraction_id, "item_count": 1}],
                               "items": [{"extraction_id": extraction_id, "item_number": 1, "fields": None}]}
        finally:
            db.rollback()


def test_unadopted_cache_links_and_incomplete_retry(reconciliation_dsn, monkeypatch):
    """Resolve a unique Ignite invoice before adoption, deferring missing or ambiguous siblings."""
    run_id, first, second, duplicate = (str(uuid.uuid4()) for _ in range(4))
    publish = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as db, db.transaction(force_rollback=True):
        flow_store.ensure_schema(db)
        db.execute(NeonCatalog().fixture("publication").install_outcomes())
        neon = temporary_exports(db, (first, second, duplicate))
        items = "pg_temp." + flow_store._runtime_views()["item_export"].split(".")[1]
        db.execute(f"update {items} set fields = %s where extraction_id = %s",
                   (json.dumps({"Numero_Factura": "INV-A"}), first))
        db.execute(f"insert into {items} select extraction_id, 2, fields from {items} where extraction_id = %s", (first,))
        monkeypatch.setattr(flow_store, "connect", lambda: nullcontext(neon))
        inputs = [{"source": "local_ledger_cache", "invoice_number": number, "ignite_extraction_id": None}
                  for number in ("INV-A", "INV-B")]
        flow_store.start_reconciliation_test(run_id, "Delayed", [], "hash")
        register_voters(db)
        outcomes = [{"outcome": "matched", "invoice_number": entry["invoice_number"], "score": 100} for entry in inputs]
        token = flow_store.stage_reconciliation_test(run_id, outcomes, inputs, "report.xlsx")
        staged = flow_store.staged_reconciliation_test(run_id)["invoice_inputs"]
        assert [entry["ignite_extraction_id"] for entry in staged] == [first, None]
        for actor in ("reviewer", "owner"):
            flow_store.finish_reconciliation_test(run_id, "completed", outcomes, actor=actor, reason="Checked",
                                                  invoice_inputs=staged, call_id=token, report_path="report.xlsx")
            if actor == "reviewer":
                token = flow_store.staged_reconciliation_test(run_id)["approval_call"]
        # A retry also repairs an earlier false acknowledgement.
        db.execute("update ignite_flow.reconciliation_runs set azure_mirror_pending = false where id = %s", (run_id,))
        # An explicit extraction ID without projected lines cannot acknowledge even one invoice.
        with db.transaction(force_rollback=True):
            db.execute(f"delete from {items}")
            assert not reconciliation_mirror.publish_test_runs(neon, run_id)
            assert flow_store.reconciliation_history(db, run_id, 1)[0]["azure_mirror_pending"]
            publish.assert_not_called()
        for ambiguous in (False, True):
            if ambiguous:
                db.execute(f"update {items} set fields = %s where fields is null", (json.dumps({"Numero_Factura": "INV-B"}),))
            assert not reconciliation_mirror.publish_test_runs(neon, run_id)
            assert flow_store.reconciliation_history(db, run_id, 1)[0]["azure_mirror_pending"]
            publish.assert_not_called()
        db.execute(f"delete from {items} where extraction_id = %s", (duplicate,))
        assert reconciliation_mirror.publish_test_runs(neon, run_id) == {run_id}
        assert [call.args[0] for call in publish.call_args_list] == ["invoices", "runs"]
        assert len(json.loads(publish.call_args_list[0].args[1])["items"]) == 3
        assert not flow_store.reconciliation_history(db, run_id, 1)[0]["azure_mirror_pending"]
        publish.side_effect = [None, RuntimeError("Azure unavailable after item publication")]
        assert not reconciliation_mirror.publish_test_run(neon, run_id)
        assert flow_store.reconciliation_history(db, run_id, 1)[0]["azure_mirror_pending"]
        publish.side_effect = None
        assert reconciliation_mirror.publish_test_run(neon, run_id)
        assert not flow_store.reconciliation_history(db, run_id, 1)[0]["azure_mirror_pending"]


def test_azure_mirror_uses_dbt_virtual_environment(monkeypatch, tmp_path):
    """The cloud dbt command links to a different environment than the application."""
    command = tmp_path / "bin" / "dbt"
    target = tmp_path / "venv" / "bin" / "dbt"
    monkeypatch.setattr(reconciliation_mirror, "dbt_executable", lambda: str(command))
    monkeypatch.setattr(reconciliation_mirror, "_azure_dbt_credentials", lambda: {})
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path: target if path == command else resolve(path))
    launch = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(reconciliation_mirror.subprocess, "run", launch)
    reconciliation_mirror._publish_dbt("runs", "[]")
    interpreter = Path(launch.call_args.args[0][0])
    assert interpreter.parent == target.parent and interpreter.stem == "python"


@pytest.mark.parametrize("executable", ["dbt", None], ids=["incomplete-settings", "missing-dbt"])
def test_incomplete_reporting_settings_preserve_saved_test(monkeypatch, executable):
    """Isolate missing dbt from invalid settings without relying on a local installation."""
    monkeypatch.setattr(reconciliation_mirror, "dbt_executable", lambda: executable)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setenv(reconciliation_mirror.AZURE_SQL_ENV, "Server=private-host")
    expected = "Incomplete Azure SQL" if executable else "requires the dbt executable"
    with pytest.raises(reconciliation_mirror.MirrorConfigurationError, match=expected):
        reconciliation_mirror._publish_dbt("invoices", "{}")
    connection = MagicMock()
    cursor = connection.return_value.__enter__.return_value.execute.return_value
    cursor.fetchall.return_value = [{"id": "test", "mirror_version": 1}]
    cursor.fetchone.return_value = {"payload": "{}", "missing_inputs": 0}
    monkeypatch.setattr(flow_store, "connect", connection)
    monkeypatch.setattr(flow_store, "reconciliation_history", Mock(return_value=[
        {"is_test": True, "status": "done", "report_ready": True}]))
    assert payment_tools.mirror_reconciliation_test("test") is False
    with pytest.raises(ToolError, match="servicio de informes") as error:
        payment_tools.mirror_reconciliation_test("test", diagnose=True, language="es")
    assert "private-host" not in str(error.value)


def test_missing_dbt_adapter_is_reported_on_explicit_retry(monkeypatch):
    """dbt-sqlserver reports an absent optional dependency in stdout with no SQLSTATE."""
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "dbt_executable", lambda: "dbt")
    monkeypatch.setattr(reconciliation_mirror, "_azure_dbt_credentials", lambda: {})
    connection = MagicMock()
    cursor = connection.return_value.__enter__.return_value.execute.return_value
    cursor.fetchall.return_value = [{"id": "test", "mirror_version": 1}]
    cursor.fetchone.return_value = {"payload": "{}", "missing_inputs": 0}
    monkeypatch.setattr(flow_store, "connect", connection)
    error = Mock(returncode=1, stdout=b"The optional dependency `pyodbc` is not installed.", stderr=b"")
    monkeypatch.setattr(reconciliation_mirror.subprocess, "run", Mock(return_value=error))
    assert payment_tools.mirror_reconciliation_test("test") is False
    monkeypatch.setattr(flow_store, "reconciliation_history", Mock(return_value=[
        {"is_test": True, "status": "done", "report_ready": True}]))
    with pytest.raises(ToolError, match="reporting service") as error:
        payment_tools.mirror_reconciliation_test("test", diagnose=True, language="en")
    assert "pyodbc" not in str(error.value)


def test_desktop_defers_azure_publish_to_the_cloud_node(monkeypatch):
    """Without managed identity, the PC leaves the dashboard pending for the cloud publisher."""
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: False)
    assert payment_tools.mirror_reconciliation_test("test") is False
    with pytest.raises(ToolError, match="cloud"):
        payment_tools.mirror_reconciliation_test("test", diagnose=True, language="en")
    assert reconciliation_mirror.publish_pending(Mock()) == set()
    assert reconciliation_mirror.publish_pending(Mock(), run_id="49955d5d-12fc-4c28-9983-a52ffaa5ccaa") == set()


def test_azure_dbt_retries_driver_failure_once(monkeypatch):
    """Retry a driver failure with the same snapshot and a new dbt process."""
    monkeypatch.setattr(reconciliation_mirror, "dbt_executable", lambda: "dbt")
    monkeypatch.setattr(reconciliation_mirror, "_azure_dbt_credentials", lambda: {})
    monkeypatch.setattr(reconciliation_mirror.time, "sleep", Mock())
    launch = Mock(side_effect=[Mock(returncode=1, stdout=b"ODBC [HY000]", stderr=b""), Mock(returncode=0)])
    monkeypatch.setattr(reconciliation_mirror.subprocess, "run", launch)

    reconciliation_mirror._publish_dbt("invoices", '{"extractions": [], "items": []}')

    assert launch.call_count == 2
    assert launch.call_args_list[0].kwargs["input"] == launch.call_args_list[1].kwargs["input"]


def test_operational_mirror_refuses_open_ended_sweeps(monkeypatch):
    """Historical pending lots stay untouched until Julian names an explicit run id."""
    neon = Mock()
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    assert reconciliation_mirror.publish_pending(neon) == set()
    assert reconciliation_mirror.publish_test_runs(neon) == set()
    neon.execute.assert_not_called()


def test_operational_mirror_keeps_run_pending_when_extraction_refresh_fails(monkeypatch):
    """A failed extraction refresh leaves the run eligible for publication retry."""
    refresh = Mock(side_effect=RuntimeError("extraction publication failed"))
    commit = Mock()
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", refresh)
    monkeypatch.setattr(reconciliation_mirror, "_commit_snapshots", commit)
    neon = Mock()
    neon.execute.return_value.fetchall.return_value = [{"id": "pending-run"}]

    assert reconciliation_mirror.publish_pending(neon, run_id="49955d5d-12fc-4c28-9983-a52ffaa5ccaa") == set()
    with pytest.raises(RuntimeError, match="extraction publication failed"):
        reconciliation_mirror.publish_pending(
            neon, run_id="49955d5d-12fc-4c28-9983-a52ffaa5ccaa", raise_on_error=True,
        )

    assert refresh.call_count == 2
    commit.assert_not_called()
    assert neon.execute.call_count == 2


def test_operational_mirror_updates_a_superseded_run_in_place(monkeypatch):
    """An existing Azure run receives replacement metadata and acknowledges the published snapshot."""
    events = Mock()
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", events.dbt)
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", events.refresh)
    run = {"id": "49955d5d-12fc-4c28-9983-a52ffaa5ccaa", "finished_at": datetime(2025, 10, 3),
           "matched": 1, "review": 0, "pending": 0, "unidentified": 0, "mirror_version": 1,
           "outcomes": [{"outcome": "matched", "superseded_by_run_id": "2622bc85-e685-4bf6-8285-a84e0dbd0318"}]}
    neon = Mock()
    neon.execute.return_value.fetchall.return_value = [run]
    neon.execute.return_value.rowcount = 1
    neon.transaction.return_value = nullcontext()
    events.attach_mock(neon.execute, "neon")

    assert reconciliation_mirror.publish_pending(neon, run_id=run["id"]) == {run["id"]}

    assert [call[0] for call in events.mock_calls] == ["neon", "neon().fetchall", "refresh", "dbt", "neon"]
    assert neon.execute.call_args_list[0].args[1][0] == run["id"]
    events.refresh.assert_called_once_with(neon, run["id"])
    stage, payload = events.dbt.call_args.args
    assert stage == "runs" and json.loads(payload)[0]["outcomes"] == run["outcomes"]


@pytest.mark.asyncio
async def test_dashboard_retry_confirms_only_a_saved_operational_success(monkeypatch):
    """A lost first response can be recovered without republishing an empty queue."""
    target = str(uuid.uuid4())
    row = {"status": "done", "report_ready": True, "is_test": False, "azure_mirror_pending": False}
    monkeypatch.setattr(flow_store, "connect", MagicMock())
    monkeypatch.setattr(flow_store, "reconciliation_history", Mock(return_value=[row]))
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publish_pending", Mock(return_value=set()))
    result = await payment_tools.publish_reconciliation_mirrors(target, language="en")
    assert "AUTOPILOT_AZURE_MIRROR=confirmed" in result
    row["azure_mirror_pending"] = True
    with pytest.raises(ToolError, match="synchronization failed"):
        await payment_tools.publish_reconciliation_mirrors(target, language="en")
    row["is_test"] = True
    assert "confirmed" not in await payment_tools.publish_reconciliation_mirrors(target, language="en")


@pytest.mark.asyncio
async def test_publish_reconciliation_mirrors_distinguishes_empty_queue_from_sync_failure(monkeypatch):
    """Missing work is a calm empty-queue reply; driver failures surface as synchronization errors."""
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(payment_tools, "publish_pending_mirrors", Mock(return_value=set()))
    empty = await payment_tools.publish_reconciliation_mirrors(
        run_id="49955d5d-12fc-4c28-9983-a52ffaa5ccaa", language="en",
    )
    assert "queue" in empty.casefold() or "nothing" in empty.casefold()
    with pytest.raises(ToolError, match="Name the reconciliation|Indica la referencia"):
        await payment_tools.publish_reconciliation_mirrors(run_id="", language="en")
    monkeypatch.setattr(payment_tools, "publish_pending_mirrors",
                        Mock(side_effect=RuntimeError("ODBC connection failed")))
    with pytest.raises(ToolError, match="synchronization failed|Falló la sincronización"):
        await payment_tools.publish_reconciliation_mirrors(
            run_id="49955d5d-12fc-4c28-9983-a52ffaa5ccaa", language="en",
        )


@pytest.mark.asyncio
async def test_retry_of_completed_request_reuses_existing_neon_run(test_inputs, monkeypatch):
    """The supplied ID resumes publication without producing another reconciliation."""
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    start = Mock(return_value={"status": "done", "matched": 1, "review": 0, "pending": 0, "unidentified": 0, "report_ready": True})
    mirror = Mock(return_value=True)
    finish = Mock()
    monkeypatch.setattr(flow_store, "start_reconciliation_test", start)
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", finish)
    monkeypatch.setattr(payment_tools, "mirror_reconciliation_test", mirror)
    monkeypatch.setattr(documents, "load_ledger", Mock(side_effect=AssertionError("Completed test was rerun")))

    result = await payment_tools.reconcile_payments(**test_inputs, test_run_id=run_id)

    assert run_id in result and "dashboard update was confirmed" in result
    assert start.call_args.args[0] == run_id
    mirror.assert_called_once_with(run_id)
    finish.assert_not_called()

def test_dbt_handoff_uses_same_id_and_cleans_up_after_failure(monkeypatch):
    """A failed dbt run is surfaced and only its own transient payload is deleted."""
    database = MagicMock()
    launch = Mock(side_effect=RuntimeError("dbt failed"))
    monkeypatch.setattr(reconciliation, "_run_dbt_model", launch)

    with pytest.raises(RuntimeError, match="dbt failed"):
        reconciliation._execute_dbt("match", {"invoices": [], "payments": []}, database)

    stage, purge, cleanup = [call.args for call in database.execute.call_args_list]
    assert "for update skip locked" in purge[0]
    request_id = stage[1][0]
    assert stage[1][1] == "match"
    launch.assert_called_once_with(request_id.hex)
    assert cleanup[0].startswith("delete from ignite_flow.reconciliation_requests")
    assert cleanup[1] == (request_id,)


def test_dbt_cli_runs_only_the_request_model(monkeypatch):
    """Use a real dbt run command and carry the connection password outside its arguments."""
    launch = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(reconciliation.shutil, "which", Mock(return_value="dbt"))
    monkeypatch.setattr(reconciliation, "database_url", lambda: "postgresql://test:example@localhost:5555/autopilot_test?sslmode=disable")
    monkeypatch.setattr(reconciliation.subprocess, "run", launch)

    request_id = "12345678123412341234123456789012"
    reconciliation._run_dbt_model(request_id)

    args = launch.call_args.args[0]
    env = launch.call_args.kwargs["env"]
    assert args[:4] == ["dbt", "run", "--target", "neon"]
    assert args[args.index("--select") + 1] == "config.materialized:" + model_config(request_model())["materialized"]
    assert args[args.index("--vars") + 1] == f"reconciliation_request_id: '{request_id}'"
    assert all("example" not in arg for arg in args)
    assert env["DBT_NEON_PASSWORD"] == "example"
    assert env["DBT_NEON_PORT"] == "5555"
    assert env["DBT_NEON_SSLMODE"] == "disable"


def test_dbt_cli_keeps_ssl_negotiable_when_the_url_omits_it(monkeypatch):
    """The CI Postgres service has no certificate, so a missing sslmode must not force one."""
    launch = Mock(return_value=Mock(returncode=0, stdout=b"", stderr=b""))
    monkeypatch.setattr(reconciliation.shutil, "which", Mock(return_value="dbt"))
    monkeypatch.setattr(reconciliation, "database_url", lambda: "postgresql://postgres:test-only@127.0.0.1:5432/autopilot_test")
    monkeypatch.setattr(reconciliation.subprocess, "run", launch)

    reconciliation._run_dbt_model("12345678123412341234123456789012")

    assert launch.call_args.kwargs["env"]["DBT_NEON_SSLMODE"] == "prefer"


def test_dbt_cli_completes_validation_and_payment_match(reconciliation_dsn, monkeypatch):
    """Resolve a stated total, validate it and match it using the actual dbt CLI.

    Raises:
        RuntimeError: dbt could not complete a reconciliation request.
        psycopg.Error: The local test database was unavailable.
    """
    if not shutil.which("dbt"):
        pytest.skip("The actual dbt integration test requires dbt on PATH")
    # Track this run's handoffs while still executing the real CLI. Other runs can share the database.
    dbt_run = Mock(wraps=reconciliation._run_dbt_model)
    monkeypatch.setattr(reconciliation, "_run_dbt_model", dbt_run)
    monkeypatch.setattr(flow_store, "database_url", lambda: reconciliation_dsn)
    monkeypatch.setattr(reconciliation, "database_url", lambda: reconciliation_dsn)
    date_paid = date(2026, 12, 2)
    invoice = reconciliation.invoice_from_rows([{
        "Numero_Factura": "F001-123", "Fecha_Factura": "2026-12-01", "Emisor": "Supplier",
        "RFC_Emisor": "12345678901", "Moneda": "PEN", "Subtotal": "90", "IVA": "10",
        "Importe_Total": "90", "Total_Factura": "100",
    }], "invoice")
    assert invoice.amounts == [100.0]
    payment = Payment(100.0, date_paid, "Supplier F001-123", "F001-123", "egreso", "bank", currency="PEN")
    validated, missing = validate_invoices([invoice], [invoice])
    assert len(validated) == 1 and not missing
    result = reconcile([invoice], [payment], today=date_paid)
    assert result["matched"][0]["score"] == 100
    with flow_store.connect() as database:
        request_ids = [uuid.UUID(call.args[0]) for call in dbt_run.call_args_list]
        assert len(request_ids) >= 3
        remaining = database.execute(
            "select count(*) as total from ignite_flow.reconciliation_requests where id = any(%s)", (request_ids,),
        ).fetchone()
    assert remaining["total"] == 0


@pytest.mark.parametrize("choice", ["approve", "reject"])
def test_persisted_proposal_is_decided_once(reconciliation_dsn, monkeypatch, choice):
    """Exercise atomic Neon decisions and retries on the disposable PostgreSQL schema.

    Raises:
        psycopg.Error: The local database could not run the proposal lifecycle.
    """
    run_id = str(uuid.uuid4())
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as database:
        try:
            flow_store.ensure_schema(database)
            monkeypatch.setattr(flow_store, "connect", lambda: nullcontext(database))
            flow_store.start_reconciliation_test(run_id, "Test", [], "hash")
            approval_call = flow_store.stage_reconciliation_test(run_id, [], [], "report.xlsx")
            assert str(uuid.UUID(approval_call)) == approval_call
            row = flow_store.reconciliation_history(database, run_id, 1)[0]
            assert row["approval_call"] and not row["report_ready"]
            assert flow_store.reconciliation_history(database, run_id, 1, pending_only=True)
            assert "esperan tu aprobación" in payment_tools.reconciliation_message(row, "es")
            assert flow_store.staged_reconciliation_test(run_id)["approval_call"] == row["approval_call"]
            register_voters(database)
            assert flow_store.finish_reconciliation_test(run_id, "completed", [], actor="owner", reason="First",
                                                         call_id=approval_call, report_path="report.xlsx") == "confirming"
            current = flow_store.staged_reconciliation_test(run_id)["approval_call"]
            assert current != approval_call
            if choice == "approve":
                flow_store.finish_reconciliation_test(run_id, "completed", [], report_path="report.xlsx",
                                                      actor="reviewer", reason="Checked", call_id=current)
            else:
                assert flow_store.reject_staged_reconciliation_test(run_id, "Checked", "reviewer", current)
            with pytest.raises(RuntimeError):
                flow_store.reject_staged_reconciliation_test(run_id, "Duplicate", "owner", current)
            with pytest.raises(RuntimeError):
                flow_store.finish_reconciliation_test(run_id, "completed", [], actor="other", reason="Duplicate")
            previous = flow_store.start_reconciliation_test(run_id, "Test", [], "hash")
            assert previous["status"] != "waiting"
            row = flow_store.reconciliation_history(database, run_id, 1)[0]
            assert not row["approval_call"] and row["owner_decision"] == choice
            assert not flow_store.reconciliation_history(database, run_id, 1, pending_only=True)
            if choice == "reject":
                assert "Rechazado" in payment_tools.reconciliation_message(row, "es")
            assert row["report_ready"] == row["azure_mirror_pending"] == (choice == "approve")
            audit = database.execute("select summary::jsonb as details from ignite_flow.reconciliation_runs where id = %s",
                                     (run_id,)).fetchone()["details"]
            assert audit["owner_actor"] == "reviewer" and audit["owner_reason"] == "Checked" and audit["decided_at"]
        finally:
            database.rollback()


def test_cross_node_draft_uses_confined_blob_copy(tmp_path, monkeypatch):
    """Another operating system's path cannot be used as a local destination for the verified copy."""
    monkeypatch.setattr(documents, "autopilot_folder", lambda *args: tmp_path)
    key = str(uuid.uuid4())
    path = payment_tools.proposal_report_path("other-host/report.xlsx", {"key": key, "sha256": "digest"})
    assert path == tmp_path / f"Reconciliation_{key}.xlsx"


@pytest.mark.parametrize("approved", [True, False])
def test_live_proposal_decision_is_atomic(reconciliation_dsn, approved):
    """A draft has no settlement, report or mirror entry until an owner accepts the exact proposal."""
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as db:
        try:
            flow_store.ensure_schema(db)
            call_id = str(uuid.uuid4())
            item = {"invoice_number": "INV-2", "outcome": "matched", "invoice_total": 45, "payment_amount": 45}
            proposal = {"approval_call": call_id, "items": [item], "artifact": {"sha256": "digest"}}
            run = {"matched": 1, "review": 0, "pending": 0, "unidentified": 0, "summary": "draft",
                   "report_path": "draft.xlsx", "owner_proposal": proposal}
            reference = flow_store.save_run(db, run, [], [item])
            row, = flow_store.reconciliation_history(db, reference, 1, pending_only=True)
            assert not row["is_test"] and not row["report_ready"] and not row["azure_mirror_pending"]
            assert row["approval_call"] == call_id and row["decision_items"] == [item]
            verify = Mock(return_value="draft.xlsx")
            with pytest.raises(RuntimeError):
                flow_store.decide_operational(db, reference, "wrong", True, "owner", "Wrong", verify)
            assert not db.execute("select 1 from ignite_flow.reconciliation_matches where run_id=%s", (reference,)).fetchone()
            register_voters(db)
            if approved:
                vote = flow_store.decide_operational(db, reference, call_id, True, "owner", "First", verify)
                assert vote["confirming"] and not verify.called
                pending, = flow_store.reconciliation_history(db, reference, 1, pending_only=True)
                assert pending["first_approver"] == "owner" and not pending["report_ready"]
                with pytest.raises(RuntimeError):
                    flow_store.decide_operational(db, reference, call_id, True, "reviewer", "Stale", verify)
                call_id = pending["approval_call"]
                for actor in ("owner", "owner_alias", "other_level", "desktop"):
                    with pytest.raises(RuntimeError):
                        flow_store.decide_operational(db, reference, call_id, True, actor, "Invalid", verify)
            flow_store.decide_operational(db, reference, call_id, approved, "reviewer", "Checked", verify)
            row, = flow_store.reconciliation_history(db, reference, 1)
            assert row["report_ready"] is approved and row["azure_mirror_pending"] is approved
            assert row["owner_decision"] == ("approve" if approved else "reject")
            with pytest.raises(psycopg.errors.RaiseException), db.transaction():
                db.execute("update ignite_flow.reconciliation_runs set status='waiting' where id=%s", (reference,))
            db.execute("update ignite_flow.reconciliation_runs set azure_mirror_pending=false where id=%s", (reference,))
            assert verify.call_count == int(approved)
            assert bool(db.execute("select 1 from ignite_flow.reconciliation_matches where run_id=%s", (reference,)).fetchone()) is approved
            with pytest.raises(RuntimeError):
                flow_store.decide_operational(db, reference, call_id, not approved, "other", "Duplicate", verify)
        finally:
            db.rollback()


def test_competing_payment_decisions(reconciliation_dsn):
    """Exactly one terminal vote wins across independent PostgreSQL connections.

    Raises:
        psycopg.Error: The isolated test database could not stage or clean up the race.
    """
    actors = [uuid.uuid4().hex for _ in range(3)]
    gate = Barrier(2)
    token = str(uuid.uuid4())
    draft = {"approval_call": token, "items": [], "artifact": {"sha256": "fixture"}}
    run = {"matched": 0, "review": 0, "pending": 0, "unidentified": 0,
           "summary": "race", "report_path": "race.xlsx", "owner_proposal": draft}
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as db:
        flow_store.ensure_schema(db)
        db.execute("""insert into ignite_flow.approval_identities(alias,person_id,approval_level)
                      select alias,gen_random_uuid(),'test' from unnest(%s::text[]) alias""", (actors,))
        key = flow_store.save_run(db, run, [], [])
        flow_store.decide_operational(db, key, token, True, actors[0], "First", Mock())
        pending, = flow_store.reconciliation_history(db, key, 1)
        db.commit()

        def vote(approved):
            """Attempt a concurrent decision against the exact same confirmation call.

            Raises:
                psycopg.Error: The disposable database is unavailable.
            """
            with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as other:
                gate.wait(timeout=15)
                try:
                    flow_store.decide_operational(other, key, pending["approval_call"], approved,
                                                  actors[1 if approved else 2], "Checked", Mock(return_value="race.xlsx"))
                except RuntimeError as exc:
                    assert "No pending proposal" in str(exc)
                    return "stale"
                return "done" if approved else "failed"

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(vote, [True, False]))
            assert results.count("stale") == 1
            final, = flow_store.reconciliation_history(db, key, 1)
            assert final["status"] in results and not final["approval_call"]
            assert final["report_ready"] == final["azure_mirror_pending"] == ("done" in results)
        finally:
            db.rollback()
            db.execute("delete from ignite_flow.reconciliation_runs where id=%s", (key,))
            db.execute("delete from ignite_flow.batches where id=%s", (draft["batch_id"],))
            db.execute("delete from ignite_flow.approval_identities where alias=any(%s)", (actors,))
            db.commit()


def test_operational_review_only_lists_undecided_cases(reconciliation_dsn):
    """Record advice once and leave operational totals unchanged."""
    run_id = str(uuid.uuid4())
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as database:
        try:
            flow_store.ensure_schema(database)
            database.execute(
                """insert into ignite_flow.reconciliation_runs
                   (id, product, status, es_prueba, report_ready, matched, foundry_reviews)
                   values (%s, 'autopilot', 'done', false, true, 3, %s::jsonb)""",
                (run_id, json.dumps({"case-1": {"invoice_number": "INV-1"}})),
            )
            row, = flow_store.reconciliation_history(database, run_id, 1, pending_only=True)
            assert list(row["review_cases"]) == ["case-1"]
            assert flow_store.record_review_decision(database, run_id, "case-1", "reject", "Mismatch", "owner")
            assert not flow_store.record_review_decision(database, run_id, "case-1", "approve", "Duplicate")
            assert not flow_store.reconciliation_history(database, run_id, 1, pending_only=True)
            assert flow_store.reconciliation_reviews(database, run_id)["case-1"]["decision"]["actor"] == "owner"
            assert flow_store.reconciliation_history(database, run_id, 1)[0]["matched"] == 3
        finally:
            database.rollback()


def test_flow_schema_bootstraps_the_batch_summary_before_constraints(reconciliation_dsn):
    """Initialize a fresh flow schema and verify that its summary view can be queried.

    Raises:
        psycopg.Error: The local test database could not execute the real bootstrap.
    """
    with psycopg.connect(reconciliation_dsn) as database:
        try:
            flow_store.ensure_schema(database)
            database.execute("select id, origin, documents from ignite_flow.v_batch_summary limit 0")
        finally:
            database.rollback()


def test_save_extraction_cleans_nuls_in_postgres(reconciliation_dsn):
    """Save and replace an extraction with NULs without changing its identity or amount.

    Raises:
        psycopg.Error: The local database could not persist the extraction.
    """
    with psycopg.connect(reconciliation_dsn, row_factory=psycopg.rows.dict_row) as database:
        try:
            flow_store.ensure_schema(database)
            document_id = database.execute(
                """insert into ignite_flow.documents(sha256, file_name, origin, product, status)
                   values ('test-nul-extraction', 'invoice.pdf', 'manual', 'autopilot', 'extracted') returning id"""
            ).fetchone()["id"]
            flow_store.save_extraction(database, document_id, {"doc_kind": "factura", "doc_number": "F001-123", "amount": 100})
            before = database.execute("select id from ignite_flow.extractions where document_id = %s", (document_id,)).fetchone()
            payload = {
                "doc_kind": "factura", "doc_number": "F001-123", "amount": 100, "currency": "PEN",
                "counterparty": "Empresa\x00SAC",
                "rows": [{"Descripcion": "Papel\x00couché", "Cantidad": 2}],
                "insights": {"notes": [{"tag\x00name": "raw\x00text", "literal": r"\u0000"}]},
            }
            flow_store.save_extraction(database, document_id, payload)
            actual = database.execute(
                "select id, doc_number, amount, currency, counterparty, rows, insights from ignite_flow.extractions where document_id = %s",
                (document_id,),
            ).fetchone()
            assert actual == {
                "id": before["id"], "doc_number": "F001-123", "amount": 100, "currency": "PEN",
                "counterparty": "Empresa SAC", "rows": [{"Descripcion": "Papel couché", "Cantidad": 2}],
                "insights": {"notes": [{"tag name": "raw text", "literal": r"\u0000"}]},
            }
            assert payload["rows"][0]["Descripcion"] == "Papel\x00couché"
        finally:
            database.rollback()

def test_dbt_purges_only_expired_handoffs(reconciliation_sql):
    """Preserve fresh requests and remove abandoned inputs and results."""
    with reconciliation_sql.transaction(force_rollback=True):
        reconciliation_sql.execute(
            """insert into ignite_flow.reconciliation_requests (id, operation, payload, result, created_at)
               values ('10000000-0000-0000-0000-000000000001', 'match', '{}', '[]', now() - interval '7 days'),
                      ('10000000-0000-0000-0000-000000000002', 'validate', '{}', null, now())"""
        )
        reconciliation._purge_stale_dbt_requests(reconciliation_sql)
        remaining = reconciliation_sql.execute(
            """select id::text from ignite_flow.reconciliation_requests
               where id in ('10000000-0000-0000-0000-000000000001', '10000000-0000-0000-0000-000000000002')"""
        ).fetchall()
        assert remaining == [{"id": "10000000-0000-0000-0000-000000000002"}]


def test_matched_foundry_audit_is_independent_of_review_queue():
    """Preserve the deterministic score and distinguish cases omitted by the advisory limit."""
    rows = [{"outcome": "matched", "score": 100}, {"outcome": "review", "details": {}},
            {"outcome": "matched", "details": {"validated_outcome": True}}]
    advice = {"status": "completed", "agent": "agent", "recommendations": [
        {"case_id": "matched-1", "recommendation": "suggested_match", "confidence": 0.85, "evidence": ["private"]}]}
    payment_tools.record_foundry_outcomes(rows, advice)
    assert rows[0]["score"] == 100
    assert payment_tools.decision_items(rows)[0]["foundry"] == {
        "case_id": "matched-1", "agent": "agent", "status": "completed",
        "recommendation": "suggested_match", "confidence": 0.85}
    assert rows[1]["details"]["foundry"]["case_id"] == "review-1"
    assert rows[2]["details"]["foundry"]["status"] == "not_selected"
    assert rows[2]["details"]["validated_outcome"]


@pytest.mark.asyncio
async def test_local_perfect_match_advisory_and_mirror_retry(cached_inputs, reconciliation_sql, monkeypatch):
    """Exercise real SQL, workbook, approvals and snapshot generation without calling cloud services.

    Raises:
        psycopg.Error: The disposable local database could not execute the reconciliation.
        OSError: The temporary payment fixture could not be written.
    """
    db = reconciliation_sql
    Path(cached_inputs["payments"][0]).write_text(
        "Date,Amount,Reference,Currency,Description\n2025-10-02,-100.00,F001-123,PEN,Supplier\n", encoding="utf-8")
    advisory = Mock(return_value={"status": "completed", "agent": "local-advisor", "recommendations": [
        {"case_id": "matched-1", "recommendation": "suggested_match", "confidence": 0.85}]})
    monkeypatch.setattr(payment_tools.foundry_reconciliation, "review_candidates", advisory)
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "start_warmup", Mock())
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", Mock())
    publish = Mock(side_effect=[RuntimeError("Simulated Azure outage"), None])
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    run_id = str(uuid.uuid4())
    with db.transaction(force_rollback=True):
        flow_store.ensure_schema(db)
        # CI starts with an empty PostgreSQL service. Render the real projection in this transaction.
        db.execute(NeonCatalog().fixture("publication").install_outcomes())
        register_voters(db)
        await payment_tools.reconcile_payments(**cached_inputs, test_run_id=run_id)
        assert advisory.call_args.args[0][0]["case_id"] == "matched-1"
        for actor in ("reviewer", "owner"):
            proposal = flow_store.staged_reconciliation_test(run_id)
            assert proposal["outcomes"][0]["score"] == 100
            publish.assert_not_called()
            reply = await payment_tools.approve_reconciliation_test(
                run_id, "approve", "Verified payment", call_id=proposal["approval_call"], actor=actor, language="en")
        assert "AUTOPILOT_AZURE_MIRROR=pending" in reply
        saved = flow_store.reconciliation_history(db, run_id, 1)[0]
        assert saved["report_ready"] and saved["azure_mirror_pending"] and not saved["review_cases"]
        evidence, = saved["foundry_results"]
        assert evidence == {"status": "completed", "agent": "local-advisor", "case_id": "matched-1",
                            "recommendation": "suggested_match", "confidence": 0.85}
        retry = await payment_tools.retry_reconciliation_test_mirror(run_id, language="en")
        assert "AUTOPILOT_AZURE_MIRROR=confirmed" in retry
        assert not flow_store.reconciliation_history(db, run_id, 1)[0]["azure_mirror_pending"]
        advisory.assert_called_once()
        assert publish.call_count == 2 and publish.call_args_list[0] == publish.call_args_list[1]
        stage, payload = publish.call_args.args
        snapshot, = json.loads(payload)
        assert stage == "runs" and snapshot["id"] == run_id and snapshot["is_test"]
        match, = snapshot["outcomes"]
        assert match["outcome"] == "matched" and match["score"] == 100 and match["foundry"] == evidence
