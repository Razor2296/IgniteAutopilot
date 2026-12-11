"""Test-mode reconciliation auditing in Neon and idempotent Azure publication."""

import json
import logging
import shutil
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.business import documents_server, flow_store, ignite_client, reconciliation, reconciliation_mirror
from mcp_servers.business.reconciliation import Invoice, Payment, reconcile, validate_invoices

logger = logging.getLogger(__name__)


def test_audit_preserves_a_formatted_invoice_number(monkeypatch):
    """Whitespace around an invoice separator cannot trigger personal-ID redaction."""
    invoice = Invoice("F004 - 00006392", datetime(2025, 10, 3).date(), "Supplier", "", "", "PEN", [50], "invoice.pdf")
    rows = [
        {"outcome": "pending", "invoice_index": 0, "payment_index": None},
    ]
    monkeypatch.setattr(reconciliation, "_execute_dbt", Mock(return_value=rows))
    result = reconcile([invoice], [])
    result["unusable"] = []
    assert documents_server.reconciliation_test_outcomes(result)[0]["invoice_number"] == "F004-00006392"


@pytest.fixture
def test_inputs(tmp_path, monkeypatch):
    """Create local fixtures with a cached invoice and make any Ignite API call fail."""
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(tmp_path))
    invoice = tmp_path / "invoice.pdf"
    invoice.write_bytes(b"synthetic invoice")
    payments = tmp_path / "payments.csv"
    payments.write_text("Date,Amount,Reference,Currency\n2025-10-02,-100.00,F001-123,PEN\n", encoding="utf-8")
    digest = documents_server.file_hash(invoice)
    ledger = {"documents": {digest: {"name": invoice.name, "type": "factura", "template": "Invoice_Standard",
                                      "sha": digest, "rows": [{
                                          "Numero_Factura": "F001-123", "Fecha_Factura": "01/10/2025",
                                          "Emisor": "Supplier", "Moneda": "PEN", "Descripcion": "Service",
                                          "Cantidad": "1", "Precio_Unitario": "100.00", "Importe_Total": "100.00",
                                      }]}}}
    monkeypatch.setattr(documents_server, "load_ledger", Mock(return_value=ledger))
    monkeypatch.setattr(documents_server, "save_ledger", Mock(side_effect=AssertionError("Test touched the live ledger")))
    monkeypatch.setattr(ignite_client, "extract", Mock(side_effect=AssertionError("Test uploaded to Ignite")))
    rows = [
        {"outcome": "matched", "invoice_index": 0, "payment_index": 0,
         "score": 90, "reasons": ["amount", "invoice number", "date"], "confidence": "high"},
    ]
    invoice_evidence = [{"idx": 0, "amounts": [100.0], "lines": 1, "missing_required_fields": False}]
    monkeypatch.setattr(reconciliation, "_execute_dbt", Mock(side_effect=[invoice_evidence, rows]))
    return {"invoices": [str(invoice)], "payments": [str(payments)], "output_path": str(tmp_path / "report.xlsx"),
            "test_label": "Invoice smoke test", "language": "en"}


@pytest.mark.asyncio
async def test_reconciliation_test_records_neon_before_reporting_azure_pending(test_inputs, monkeypatch):
    """The same ID is used for registration, outcomes, and Azure publication."""
    calls = Mock()
    calls.start.return_value = {"status": "waiting"}
    calls.mirror.return_value = False
    monkeypatch.setattr(flow_store, "start_reconciliation_test", calls.start)
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", calls.finish)
    monkeypatch.setattr(flow_store, "mark_reconciliation_report_ready", calls.ready)
    monkeypatch.setattr(documents_server, "mirror_reconciliation_test", calls.mirror)

    summary = await documents_server.reconcile_payments(**test_inputs)

    assert [call[0] for call in calls.mock_calls] == ["start", "finish", "ready", "mirror"]
    run_id = calls.start.call_args.args[0]
    assert calls.finish.call_args.args[:2] == (run_id, "completed")
    assert [row["outcome"] for row in calls.finish.call_args.args[2]] == ["matched"]
    calls.mirror.assert_called_once_with(run_id)
    calls.ready.assert_called_once_with(run_id, test_inputs["output_path"])
    assert run_id in summary and "mirror is pending" in summary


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
        await documents_server.reconcile_payments(**test_inputs, refresh_extractions=refresh)

    finish.assert_called_once_with(start.call_args.args[0], "failed", [], "ToolError")
    ignite_client.extract.assert_not_called()


@pytest.mark.asyncio
async def test_reconciliation_test_does_not_publish_after_neon_write_failure(test_inputs, monkeypatch):
    """A failed outcomes update returns an incomplete error and leaves Azure untouched."""
    monkeypatch.setattr(flow_store, "start_reconciliation_test", Mock(return_value={"status": "waiting"}))
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", Mock(side_effect=psycopg.OperationalError))
    mirror = Mock()
    monkeypatch.setattr(documents_server, "mirror_reconciliation_test", mirror)

    with pytest.raises(ToolError, match="results could not be confirmed in Neon"):
        await documents_server.reconcile_payments(**test_inputs)

    mirror.assert_not_called()


@pytest.mark.asyncio
async def test_failed_export_never_queues_or_mirrors_a_saved_test(test_inputs, monkeypatch):
    """Existing report files leave the completed Neon run ineligible for mirroring."""
    Path(test_inputs["output_path"]).write_bytes(b"keep this report")
    events = Mock()
    events.start.return_value = {"status": "waiting"}
    monkeypatch.setattr(flow_store, "start_reconciliation_test", events.start)
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", events.finish)
    monkeypatch.setattr(flow_store, "mark_reconciliation_report_ready", events.ready)
    monkeypatch.setattr(documents_server, "mirror_reconciliation_test", events.mirror)

    with pytest.raises(ToolError, match="saved in Neon, but its Excel export failed"):
        await documents_server.reconcile_payments(**test_inputs)

    assert [call[0] for call in events.mock_calls] == ["start", "finish"]
    assert Path(test_inputs["output_path"]).read_bytes() == b"keep this report"


def test_azure_retry_acknowledges_only_after_commit(monkeypatch):
    """The same run ID is retried if commit succeeds but Neon acknowledgment fails."""
    monkeypatch.setattr(reconciliation_mirror, "enabled", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", object())
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    run = {"id": run_id, "finished_at": datetime(2025, 10, 3),
           "matched": 1, "review": 0, "pending": 0, "unidentified": 0, "mirror_version": 1, "outcomes": [{"outcome": "matched"}]}
    azure = Mock()
    cursor = azure.cursor.return_value
    cursor.execute.return_value.fetchone.return_value = (True, 1, 1, 0, 0, 0, json.dumps(run["outcomes"]))
    monkeypatch.setattr(reconciliation_mirror, "_connect_azure", lambda: azure)
    events = Mock()
    events.attach_mock(azure.commit, "commit")
    neon = Mock()
    neon.execute.side_effect = [Mock(**{"fetchone.return_value": run}), psycopg.OperationalError(),
                                Mock(**{"fetchone.return_value": run}), Mock()]
    events.attach_mock(neon.execute, "neon")

    assert reconciliation_mirror.publish_test_run(neon, run_id) is False
    assert reconciliation_mirror.publish_test_run(neon, run_id) is True
    assert [call[0] for call in events.mock_calls] == ["neon", "commit", "neon", "neon", "commit", "neon"]
    inserts = [call.args for call in cursor.execute.call_args_list if "insert into" in call.args[0]]
    assert len(inserts) == 2 and inserts[0] == inserts[1]
    assert "if not exists" in inserts[0][0] and inserts[0][-1] == 1


def test_azure_mirror_uses_container_managed_identity(monkeypatch):
    """The hosted MCP node requests the SQL token with its assigned identity."""
    monkeypatch.setenv(reconciliation_mirror.MANAGED_IDENTITY_ENDPOINT_ENV, "https://identity.example/")
    monkeypatch.setenv(reconciliation_mirror.MANAGED_IDENTITY_CLIENT_ENV, "container-client-id")
    monkeypatch.setenv(reconciliation_mirror.AZURE_SQL_ENV, "Driver={ODBC Driver 18 for SQL Server}")
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=factory.return_value)
    factory.return_value.__exit__ = Mock(return_value=False)
    factory.return_value.get_token.return_value.token = "sample-token"
    monkeypatch.setattr(reconciliation_mirror, "ManagedIdentityCredential", factory)
    cli = Mock()
    monkeypatch.setattr(reconciliation_mirror, "AzureCliCredential", cli)
    driver = Mock()
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", driver)

    assert reconciliation_mirror._connect_azure() == driver.connect.return_value

    factory.assert_called_once_with(client_id="container-client-id")
    factory.return_value.get_token.assert_called_once_with(reconciliation_mirror.TOKEN_SCOPE)
    cli.assert_not_called()


def test_invoice_extractions_commit_together(monkeypatch):
    """The parent and item dbt snapshots commit as a single Azure unit."""
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", object())
    azure = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_connect_azure", lambda: azure)
    neon = Mock()
    neon.execute.return_value.fetchone.return_value = {"extractions": "parents", "items": "items"}

    reconciliation_mirror.publish_invoice_extractions(neon)

    assert [call[0] for call in azure.mock_calls] == ["execute", "execute", "commit", "close"]
    assert azure.execute.call_args_list[0].args[1] == "parents"
    assert azure.execute.call_args_list[1].args[1] == "items"


def test_invoice_item_failure_does_not_commit_parent_snapshot(monkeypatch):
    """A failed item write closes the Azure transaction without committing the parent."""
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", object())
    azure = Mock()
    azure.execute.side_effect = [None, RuntimeError("item write failed")]
    monkeypatch.setattr(reconciliation_mirror, "_connect_azure", lambda: azure)
    neon = Mock()
    neon.execute.return_value.fetchone.return_value = {"extractions": "parents", "items": "items"}

    with pytest.raises(RuntimeError, match="item write failed"):
        reconciliation_mirror.publish_invoice_extractions(neon)

    azure.commit.assert_not_called()
    azure.close.assert_called_once_with()


def test_operational_mirror_keeps_run_pending_when_extraction_refresh_fails(monkeypatch):
    """A failed extraction refresh leaves the run eligible for publication retry."""
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", object())
    refresh = Mock(side_effect=RuntimeError("extraction publication failed"))
    commit = Mock()
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", refresh)
    monkeypatch.setattr(reconciliation_mirror, "_commit_snapshots", commit)
    neon = Mock()
    neon.execute.return_value.fetchall.return_value = [{"id": "pending-run"}]

    reconciliation_mirror.publish_pending(neon)

    refresh.assert_called_once_with(neon)
    commit.assert_not_called()
    assert neon.execute.call_count == 1


def test_operational_mirror_updates_a_superseded_run_in_place(monkeypatch):
    """An existing Azure run receives replacement metadata and acknowledges the published snapshot."""
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", object())
    azure = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_connect_azure", lambda: azure)
    refresh = Mock()
    monkeypatch.setattr(reconciliation_mirror, "publish_invoice_extractions", refresh)
    run = {"id": "49955d5d-12fc-4c28-9983-a52ffaa5ccaa", "finished_at": datetime(2025, 10, 3),
           "matched": 1, "review": 0, "pending": 0, "unidentified": 0, "mirror_version": 1,
           "outcomes": [{"outcome": "matched", "superseded_by_run_id": "2622bc85-e685-4bf6-8285-a84e0dbd0318"}]}
    azure.cursor.return_value.execute.return_value.fetchone.return_value = (False, 1, 1, 0, 0, 0, json.dumps(run["outcomes"]))
    neon = Mock()
    neon.execute.return_value.fetchall.return_value = [run]
    events = Mock()
    events.attach_mock(azure.commit, "commit")
    events.attach_mock(neon.execute, "neon")

    reconciliation_mirror.publish_pending(neon)

    refresh.assert_called_once_with(neon)
    assert [call[0] for call in events.mock_calls] == ["neon", "neon().fetchall", "commit", "neon"]
    sql, payload, version, *params = azure.cursor.return_value.execute.call_args_list[0].args
    assert "update mirror.reconciliation_runs" in sql
    assert version == 1 and run["id"] in params and "superseded_by_run_id" in payload
    assert "pending.outcomes" in neon.execute.call_args.args[0]


@pytest.mark.asyncio
async def test_retry_of_completed_request_reuses_existing_neon_run(test_inputs, monkeypatch):
    """The supplied ID resumes publication without producing another reconciliation."""
    run_id = "49955d5d-12fc-4c28-9983-a52ffaa5ccaa"
    start = Mock(return_value={"status": "done", "matched": 1, "review": 0, "pending": 0, "unidentified": 0, "report_ready": True})
    mirror = Mock(return_value=True)
    finish = Mock()
    monkeypatch.setattr(flow_store, "start_reconciliation_test", start)
    monkeypatch.setattr(flow_store, "finish_reconciliation_test", finish)
    monkeypatch.setattr(documents_server, "mirror_reconciliation_test", mirror)
    monkeypatch.setattr(documents_server, "load_ledger", Mock(side_effect=AssertionError("Completed test was rerun")))

    result = await documents_server.reconcile_payments(**test_inputs, test_run_id=run_id)

    assert run_id in result and "mirror confirmed" in result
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
    assert args[args.index("--select") + 1] == "int_ejecutar_conciliacion"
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
        remaining = database.execute("select count(*) as total from ignite_flow.reconciliation_requests").fetchone()
    assert remaining["total"] == 0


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
