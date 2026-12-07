"""Test-mode reconciliation auditing in Neon and idempotent Azure publication."""

import json
import logging
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.business import documents_server, flow_store, ignite_client, reconciliation_mirror
from mcp_servers.business.reconciliation import Invoice, reconcile

logger = logging.getLogger(__name__)


def test_audit_preserves_a_formatted_invoice_number():
    """Whitespace around an invoice separator cannot trigger personal-ID redaction."""
    invoice = Invoice("F004 - 00006392", datetime(2025, 10, 3).date(), "Supplier", "", "", "PEN", [50], "invoice.pdf")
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


def test_operational_mirror_updates_a_superseded_run_in_place(monkeypatch):
    """An existing Azure run receives replacement metadata and acknowledges the published snapshot."""
    monkeypatch.setattr(reconciliation_mirror, "pyodbc", object())
    azure = Mock()
    monkeypatch.setattr(reconciliation_mirror, "_connect_azure", lambda: azure)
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
