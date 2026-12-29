"""Exercise invoice identity and publication on disposable PostgreSQL schemas."""

import json
import logging
import os
import re
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest
from jinja2 import Environment, StrictUndefined
from psycopg import sql
from psycopg.rows import dict_row

from mcp_servers.business.conciliacion_pagos import flow_store, reconciliation, reconciliation_mirror

from ..dbt_objects.neon_catalog import NeonCatalog

logger = logging.getLogger(__name__)
# Capture the opt-in before the autouse fixture clears AUTOPILOT_* for each test.
_SQLSERVER_TEST_TARGET = os.getenv("AUTOPILOT_TEST_LOCAL_SQLSERVER")


@pytest.fixture
def db(reconciliation_dsn):
    """Use isolated schemas and roll back the whole scenario, including the DDL."""
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as conn, conn.transaction(force_rollback=True):
        # The CLI tests can leave real tables in autopilot_test. Rollback restores the original schemas.
        for name in ("ignite", "ignite_flow", NeonCatalog().schema):
            if conn.execute("select to_regnamespace(%s) as existing", (name,)).fetchone()["existing"] is not None:
                conn.execute(sql.SQL("alter schema {} rename to {}").format(
                    sql.Identifier(name), sql.Identifier(f"saved_{name}_{uuid.uuid4().hex}")))
            conn.execute(sql.SQL("create schema {}").format(sql.Identifier(name)))
        conn.execute("""
            create table ignite.extractions(id uuid primary key default gen_random_uuid(), file_name text,
                file_size_bytes int, template_used text, created_at timestamptz default now(), extracted_info jsonb,
                file_type text, llm_provider text, model_used text, duration_seconds numeric, prompt_tokens int,
                completion_tokens int, total_tokens int);
            create table ignite_flow.documents(id uuid primary key, file_name text, size_bytes int, created_at timestamptz default now());
            create table ignite_flow.extractions(id uuid default gen_random_uuid(), document_id uuid unique,
                ignite_extraction_id uuid unique, template text, doc_kind text, amount numeric, currency text,
                doc_date date, counterparty text, doc_number text, via text, rows jsonb, insights jsonb,
                superseded_ignite_ids uuid[] default '{}');
        """)
        yield conn


def invoice(db, tax="A123"):
    """Create one pending invoice and retain the revision seen by a reviewer."""
    doc = str(uuid.uuid4())
    db.execute("insert into ignite_flow.documents(id,file_name,size_bytes) values (%s,'invoice.pdf',100)", (doc,))
    data = dict(doc_kind="factura", template="Invoice_Standard", amount=10, doc_number="F001",
                counterparty="Supplier A", rows=[{"RFC_Emisor": tax}])
    flow_store.save_extraction(db, doc, data)
    return doc, data


def source(db):
    """Create a candidate without relying on the original file name."""
    return str(db.execute("""insert into ignite.extractions(file_name,file_size_bytes,template_used)
                             values ('temp.pdf',100,'Invoice_Standard') returning id""").fetchone()["id"])


@pytest.mark.parametrize("documents,sources,expected", [(1, 1, 1), (2, 1, 0), (1, 2, 0), (2, 2, 0)])
def test_unambiguous_linking(db, documents, sources, expected, monkeypatch):
    """Only a one-to-one candidate can be attached automatically."""
    for _ in range(documents):
        invoice(db)
    for _ in range(sources):
        source(db)
    assert flow_store.link_pending_extractions(db) == expected
    assert flow_store.link_pending_extractions(db) == 0
    monkeypatch.setattr(flow_store, "ADOPT_DELAY_MINUTES", 0)
    db.execute("update ignite.extractions set created_at = now() - interval '1 minute'")
    assert flow_store.external_extractions(db, 10) == []


@pytest.mark.parametrize("old,new,issuer,result", [
    ("A123", "B234", "Supplier A", "different_invoice"),
    ("A123", "", "Supplier A", "different_invoice"),
    ("", "", "Supplier B", "different_invoice"),
    ("", "", "Supplier A", "replaced"),
    ("A123", "a123", "Supplier A", "replaced"),
])
def test_correction_identity(db, old, new, issuer, result):
    """Reject conflicting or one-sided tax evidence and cross-supplier replacement."""
    doc, data = invoice(db, old)
    key = source(db)
    draft = flow_store.invoice_reprocess_source(db, key, doc)
    data.update(expected_revision=draft["expected_revision"], counterparty=issuer, amount=30, rows=[{"RFC_Emisor": new}])
    assert flow_store.overwrite_invoice_extraction(db, doc, key, data) == result
    assert db.execute("select amount from ignite_flow.extractions").fetchone()["amount"] == (30 if result == "replaced" else 10)


def test_concurrent_correction_drafts(db):
    """Two drafts reading the same revision cannot both replace the document."""
    doc, data = invoice(db)
    first, second = source(db), source(db)
    data.update(expected_revision=flow_store.invoice_reprocess_source(db, first, doc)["expected_revision"])
    assert flow_store.overwrite_invoice_extraction(db, doc, first, data) == "replaced"
    assert flow_store.overwrite_invoice_extraction(db, doc, second, data) == "stale_revision"


def test_publication_family_and_retry(db, monkeypatch):
    """Publish the transitive correction family atomically, leaving other runs untouched."""
    scenario = NeonCatalog().fixture("publication")
    db.execute(scenario.setup())
    ids = [str(uuid.uuid4()) for _ in range(4)]
    for key in ids:
        db.execute("insert into ignite_flow.reconciliation_runs(id) values (%s)", (key,))
    for old, new in zip(ids[:2], ids[1:3], strict=True):
        db.execute("insert into ignite_flow.reconciliation_matches values (%s,%s)", (old, new))
    assert db.execute(scenario.history()).fetchone()["n"] == 4
    assert db.execute(scenario.current()).fetchone()["resultados"] == 2
    publish = Mock(side_effect=[RuntimeError("Azure unavailable"), None])
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    db.execute(scenario.duplicate(), (ids[0],))
    assert not reconciliation_mirror.publish_pending(db, run_id=ids[2], refresh_extractions=False)
    publish.assert_not_called()
    db.execute(scenario.clear_duplicates())
    assert not reconciliation_mirror.publish_pending(db, run_id=ids[2], refresh_extractions=False)
    assert db.execute("select bool_and(azure_mirror_pending) as pending from ignite_flow.reconciliation_runs").fetchone()["pending"]

    def race(stage, payload):
        """Simulate another correction just before the last snapshot is acknowledged."""
        assert stage == "runs"
        db.execute("update ignite_flow.reconciliation_runs set mirror_version=mirror_version+1 where id=%s",
                   (json.loads(payload)[-1]["id"],))

    publish.side_effect = race
    with pytest.raises(RuntimeError, match="version changed"):
        reconciliation_mirror.publish_pending(db, run_id=ids[2], refresh_extractions=False, raise_on_error=True)
    assert db.execute("select bool_and(azure_mirror_pending) as pending from ignite_flow.reconciliation_runs").fetchone()["pending"]
    publish.side_effect = None
    assert reconciliation_mirror.publish_pending(db, run_id=ids[2], refresh_extractions=False, raise_on_error=True) == set(ids[:3])
    assert {r["id"] for r in json.loads(publish.call_args.args[1])} == set(ids[:3])
    assert db.execute("select id::text from ignite_flow.reconciliation_runs where azure_mirror_pending").fetchall() == [{"id": ids[3]}]


@pytest.mark.parametrize("template,status", [("Invoice_Standard", "projected_items"), ("Factura", "projected_items"),
                                              ("Invoice_Custom", "projected_items"), ("Invoice_Unknown", "unsupported_template")])
def test_invoice_projection(db, template, status):
    """The payload marks unsupported templates explicitly and supported rows can shrink to zero."""
    scenario = NeonCatalog().fixture("invoice_export")
    db.execute(scenario.setup())
    source(db)
    for size in (5, 3, 0):
        db.execute("update ignite.extractions set template_used=%s, extracted_info=%s::jsonb",
                   (template, json.dumps([{"Numero_Factura": "F001"}] * size)))
        payload = db.execute(scenario.payload()).fetchone()["payload"]
        assert json.loads(payload)["item_projection"] == ("empty_items" if not size and status == "projected_items" else status)
        assert db.execute(scenario.item_count()).fetchone()["n"] == (
            size if status == "projected_items" else 0)


@pytest.mark.skipif(_SQLSERVER_TEST_TARGET not in {"1", "localdb"}, reason="Opt in to localhost tempdb rollback tests")
def test_sql_server_item_snapshot():
    """Run the real publication macros and report views inside a disposable tempdb transaction."""
    driver = reconciliation_mirror.pyodbc
    schema = "review_" + uuid.uuid4().hex
    project = reconciliation.DBT_PROJECT
    macro = (project / "macros/conciliacion_pagos/publish_azure_reconciliation_mirror.sql").read_text(encoding="utf-8")
    views = (project / "sql/conciliacion_pagos/04_neon_mirror.sql").read_text(encoding="utf-8")
    env = Environment(undefined=StrictUndefined)
    env.globals.update(config=lambda **kwargs: "", target=SimpleNamespace(name="azure_mirror", schema=schema),
                       source=lambda namespace, name: schema + "." + name, ref=lambda name: schema + "." + name)
    template = env.from_string(macro + "{{ publish_azure_reconciliation_mirror(stage) }}")
    localdb = _SQLSERVER_TEST_TARGET == "localdb"
    server = r"(localdb)\AutopilotUnit" if localdb else "localhost"
    installed = driver.drivers()
    odbc = next(name for name in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server") if name in installed)
    connection = driver.connect(f"DRIVER={{{odbc}}};SERVER={server};DATABASE=tempdb;"
                                f"Trusted_Connection=yes;TrustServerCertificate=yes;Encrypt={'no' if localdb else 'yes'}",
                                timeout=6, autocommit=True)
    cursor = connection.cursor()

    def publish(stage, payload):
        """Run each macro in its own batch without leaving the outer test transaction."""
        data = json.dumps(payload)
        size = reconciliation_mirror.PAYLOAD_CHUNK_SIZE
        chunks = [data[start:start + size] for start in range(0, len(data), size)]
        sql = template.render(stage=stage,
                              source=lambda namespace, name: SimpleNamespace(include=lambda **kwargs: schema + "." + name),
                              env_var=lambda name, *args: str(len(chunks)) if name.endswith("CHUNKS") else chunks[int(name.split("_")[-1])],
                              statement=lambda *args, caller, **kwargs: caller())
        cursor.execute("exec sp_executesql ?", sql)
        while cursor.nextset():
            pass

    def snapshot(key, count, number="A1"):
        """Build a complete invoice, including the explicit empty case."""
        fields = {"Numero_Factura": number, "Emisor": "Supplier"}
        status = "projected_items" if count else "empty_items"
        return {"extractions": [dict(extraction_id=key, item_count=count, item_projection=status, extracted_info=[fields] * count)],
                "items": [dict(extraction_id=key, item_number=i + 1, fields=fields) for i in range(count)]}

    try:
        assert cursor.execute("select db_name()").fetchval() == "tempdb"
        cursor.execute("begin transaction")
        cursor.execute("create schema " + schema)
        first = str(uuid.uuid4())
        invoices = [snapshot(str(uuid.uuid4()), 20, f"TEST-{index}") for index in range(15)]
        invoices[0]["extractions"][0]["processed_at"] = "2026-12-01T00:00:00Z"
        second = invoices[0]["extractions"][0]["extraction_id"]
        batch_data = {key: [row for invoice in invoices for row in invoice[key]] for key in ("extractions", "items")}
        publish("invoices", snapshot(first, 5))
        # Match the cloud writer's grants. A new invoice and its retry need no deletion.
        cursor.execute(f"create user [{schema}] without login")
        cursor.execute(f"grant select, insert, update on schema::{schema} to [{schema}]")
        cursor.execute(f"execute as user = '{schema}'")
        try:
            for _ in range(2):
                publish("invoices", batch_data)
                counts = cursor.execute(
                    f"select Numero_Factura, count(*), count(distinct item_number) from {schema}.invoice_extraction_items "
                    "where Numero_Factura like 'TEST-%' group by Numero_Factura")
                assert {tuple(row) for row in counts} == {(f"TEST-{index}", 20, 20) for index in range(15)}
        finally:
            cursor.execute("revert")
        for batch in re.split(r"(?im)^GO\s*$", views.replace("mirror.", schema + ".").replace("N'mirror'", "N'" + schema + "'")):
            if batch.strip():
                cursor.execute(batch)
        count_sql = f"select count(*) from {schema}.invoice_extraction_items where extraction_id=?"
        for size in (3, 3, 0):
            publish("invoices", snapshot(first, size))
            assert cursor.execute(count_sql, first).fetchval() == size
            assert cursor.execute(count_sql, second).fetchval() == 20
        runs = [dict(id=str(uuid.uuid4()), finished_at="2026-12-24T14:00:00Z", matched=1, review=0, pending=0,
                     unidentified=0, outcomes=[dict(outcome="matched")], is_test=False, mirror_version=1) for _ in range(2)]
        publish("runs", runs[:1])
        runs[0].update(mirror_version=2, outcomes=[dict(outcome="matched", superseded_by_run_id=runs[1]["id"])])
        publish("runs", runs)
        check_invoice_isolation(cursor, schema, publish, snapshot, invoices, project, env)
        incomplete = snapshot(second, 3)
        incomplete["items"].pop()
        with pytest.raises(driver.Error, match="50004"):
            publish("invoices", incomplete)
    finally:
        try:
            cursor.execute("if @@trancount > 0 rollback transaction")
            assert cursor.execute("select schema_id(?)", schema).fetchval() is None
        finally:
            connection.close()


def check_invoice_isolation(cursor, schema, publish, snapshot, invoices, project, env):
    """Test mixed use, collisions, supersession and the 15-invoice audit batch with real SQL Server views."""
    checks = (project / "tests/conciliacion_pagos/azure/invoice_visibility.sql.jinja").read_text(encoding="utf-8")

    def visible():
        """Read the operational invoice and item counts without embedding production relations."""
        return tuple(cursor.execute(env.from_string(checks).render()).fetchone())

    def run(test, entries, day):
        """Build a published snapshot with the requested provenance."""
        return dict(id=str(uuid.uuid4()), finished_at=f"2026-12-{day:02d}T14:00:00Z", matched=len(entries),
                    review=0, pending=0, unidentified=0, outcomes=entries, is_test=test, mirror_version=1)

    def findings(path):
        """Execute the dbt data test against the isolated schema and return offending entity IDs."""
        source = (project / "tests/conciliacion_pagos" / path).read_text(encoding="utf-8")
        query = env.from_string(source).render()
        return [str(row[0]).lower() for row in cursor.execute(query)]

    relationships = "azure/assert_mirror_relationships.sql"
    scope = "azure/assert_operational_outcome_scope.sql"
    assert findings(scope) == []
    warnings = "warn_invoice_headers.sql"
    test_rows = [dict(outcome="matched", invoice_number=f"TEST-{index}",
                      extraction_id=invoice["extractions"][0]["extraction_id"] if index else None)
                 for index, invoice in enumerate(invoices)]
    practice = run(True, test_rows, 20)
    no_link = run(False, [dict(outcome="matched", invoice_number="TEST-0")], 10)
    synthetic = run(False, [dict(test_rows[1], is_test=True)], 10)
    publish("runs", [practice, no_link, synthetic])
    assert findings(scope) == []
    assert visible() == (0, 0, 15, 300)
    # A newer test-only revision of the same invoice cannot displace the operational extraction.
    key = str(uuid.uuid4())
    live = snapshot(key, 2, "TEST-0")
    live["extractions"][0]["processed_at"] = "2025-01-01T00:00:00Z"
    publish("invoices", live)
    evidence = dict(outcome="matched", invoice_number="TEST-0", extraction_id=key)
    migration = (project / "sql/conciliacion_pagos/09_recover_invoice_links.sql").read_text(encoding="utf-8")
    migration = migration.replace("mirror.", schema + ".")
    saved = f"select outcomes from {schema}.reconciliation_runs where run_id=?"
    older, current = run(False, [evidence], 11), run(False, [evidence], 12)
    older["outcomes"] = [dict(outcome="matched", invoice_number="TEST-0", audit="keep")]
    publish("runs", [older])
    assert visible() == (0, 0, 16, 302)
    for _ in range(2):
        original = cursor.execute(saved, older["id"]).fetchval()
        cursor.execute(migration, older["id"], 1, original, json.dumps([evidence]))
        while cursor.nextset():
            pass
        assert json.loads(cursor.execute(saved, older["id"]).fetchval()) == [dict(evidence, audit="keep")]
    assert visible() == (1, 2, 16, 302)
    publish("runs", [current, run(True, [evidence], 21)])
    assert visible() == (1, 2, 16, 302)
    assert findings(relationships) == findings(warnings) == []
    # Conflicting header values raise one warning without hiding the invoice or its lines.
    conflicting = dict(live["items"][1]["fields"], Numero_Factura="TEST-OTHER", Emisor="Another supplier")
    live["items"][1]["fields"] = conflicting
    live["extractions"][0]["extracted_info"][1] = conflicting
    publish("invoices", live)
    assert findings(warnings) == [key]
    assert visible() == (1, 2, 16, 302)
    for record in (current, older):
        record.update(mirror_version=2, outcomes=[dict(evidence, superseded_by_run_id=no_link["id"])])
        publish("runs", [record])
        assert visible() == ((1, 2, 16, 302) if record is current else (0, 0, 16, 302))

    assert findings(relationships) == []
    # A non-authoritative projection retains the last two lines for audit.
    for mode in ("unsupported_template", "incomplete_items"):
        publish("invoices", live)
        retained = snapshot(key, 0)
        retained["extractions"][0].update(item_projection=mode, extracted_info=None)
        publish("invoices", retained)
        assert visible() == (0, 0, 16, 302)
        assert findings(relationships) == []
    publish("invoices", snapshot(key, 0))
    assert visible() == (0, 0, 15, 300)
    assert findings(relationships) == []
    # Corrupt only the declared count in tempdb to verify both authoritative modes.
    for count in (0, 2):
        publish("invoices", snapshot(key, count))
        cursor.execute(f"update {schema}.invoice_extractions set payload = json_modify(payload, '$.item_count', 1) "
                       "where extraction_id = ?", key)
        assert findings(relationships) == [key]
    publish("invoices", live)
    orphan = run(False, [dict(evidence, extraction_id=str(uuid.uuid4()))], 22)
    cross_scope = run(False, [dict(evidence, superseded_by_run_id=practice["id"])], 23)
    missing = run(False, [dict(evidence, superseded_by_run_id=str(uuid.uuid4()))], 24)
    cycle = run(False, [dict(evidence)], 25)
    cycle["outcomes"][0]["superseded_by_run_id"] = cycle["id"]
    invalid = [orphan, cross_scope, missing, cycle]
    publish("runs", invalid)
    assert sorted(findings(relationships)) == sorted(record["id"] for record in invalid)
