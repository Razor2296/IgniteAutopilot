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

from mcp_servers.business import flow_store, reconciliation, reconciliation_mirror

logger = logging.getLogger(__name__)


@pytest.fixture
def db(reconciliation_dsn):
    """Use isolated schemas and roll back the whole scenario, including the DDL."""
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as conn, conn.transaction(force_rollback=True):
        # The CLI tests can leave real tables in autopilot_test. Rollback restores the original schemas.
        for name in ("ignite", "ignite_flow", "rpt_conciliacion"):
            if conn.execute("select to_regnamespace(%s) as existing", (name,)).fetchone()["existing"] is not None:
                conn.execute(sql.SQL("alter schema {} rename to {}").format(
                    sql.Identifier(name), sql.Identifier(f"saved_{name}_{uuid.uuid4().hex}")))
        conn.execute("""
            create schema if not exists ignite;
            create schema if not exists ignite_flow;
            create schema if not exists rpt_conciliacion;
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


def install(db, name):
    """Render actual dbt views with the test target's relation names."""
    root = reconciliation.DBT_PROJECT / "models" / "conciliacion_pagos" / "neon"
    model, = root.rglob(name + ".sql")
    template = Environment(undefined=StrictUndefined).from_string(model.read_text(encoding="utf-8"))
    body = template.render(config=lambda **_: "", source=lambda s, t: s + "." + t, ref=lambda t: "rpt_conciliacion." + t)
    db.execute(f"create view rpt_conciliacion.{name} as " + body)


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
    db.execute("""
        create table ignite_flow.reconciliation_runs(id uuid primary key, status text default 'done', report_ready bool default true,
            es_prueba bool default false, azure_mirror_pending bool default true, finished_at timestamptz default now(),
            matched int default 1, review int default 0, pending int default 0, unidentified int default 0, mirror_version bigint default 1);
        create table ignite_flow.reconciliation_matches(run_id uuid, superseded_by_run_id uuid);
        create table rpt_conciliacion.rpt_flow_duplicados_confirmados(run_ids uuid[]);
        create view rpt_conciliacion.int_flow_mirror_outcomes as select id as run_id, '[]'::jsonb as outcomes
            from ignite_flow.reconciliation_runs where status='done' and report_ready;
    """)
    for model in ("int_flow_publication_dependencies", "rpt_flow_lotes_publicables", "rpt_flow_resumen_historico"):
        install(db, model)
    ids = [str(uuid.uuid4()) for _ in range(4)]
    for key in ids:
        db.execute("insert into ignite_flow.reconciliation_runs(id) values (%s)", (key,))
    for old, new in zip(ids[:2], ids[1:3], strict=True):
        db.execute("insert into ignite_flow.reconciliation_matches values (%s,%s)", (old, new))
    db.execute("create view rpt_conciliacion.rpt_flow_cruce_erp as select id as corrida_id, 'matched'::text as motivo_estado_negocio "
               "from ignite_flow.reconciliation_runs where id not in (select run_id from ignite_flow.reconciliation_matches)")
    install(db, "rpt_flow_resumen_vigente")
    assert db.execute("select sum(conciliados) as n from rpt_conciliacion.rpt_flow_resumen_historico").fetchone()["n"] == 4
    assert db.execute("select resultados from rpt_conciliacion.rpt_flow_resumen_vigente").fetchone()["resultados"] == 2
    publish = Mock(side_effect=[RuntimeError("Azure unavailable"), None])
    monkeypatch.setattr(reconciliation_mirror, "publishes_locally", lambda: True)
    monkeypatch.setattr(reconciliation_mirror, "_publish_dbt", publish)
    db.execute("insert into rpt_conciliacion.rpt_flow_duplicados_confirmados values (array[%s::uuid])", (ids[0],))
    assert not reconciliation_mirror.publish_pending(db, run_id=ids[2], refresh_extractions=False)
    publish.assert_not_called()
    db.execute("delete from rpt_conciliacion.rpt_flow_duplicados_confirmados")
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
    install(db, "rpt_azure_invoice_extractions")
    install(db, "rpt_azure_invoice_extraction_items")
    source(db)
    for size in (5, 3, 0):
        db.execute("update ignite.extractions set template_used=%s, extracted_info=%s::jsonb",
                   (template, json.dumps([{"Numero_Factura": "F001"}] * size)))
        payload = db.execute("select payload from rpt_conciliacion.rpt_azure_invoice_extractions").fetchone()["payload"]
        assert json.loads(payload)["item_projection"] == ("empty_items" if not size and status == "projected_items" else status)
        assert db.execute("select count(*) as n from rpt_conciliacion.rpt_azure_invoice_extraction_items").fetchone()["n"] == (
            size if status == "projected_items" else 0)


@pytest.mark.skipif(os.getenv("AUTOPILOT_TEST_LOCAL_SQLSERVER") != "1", reason="Opt in to localhost tempdb rollback tests")
def test_sql_server_item_snapshot():
    """Run the real publication macros and report views inside a disposable tempdb transaction."""
    driver = reconciliation_mirror.pyodbc
    schema = "review_" + uuid.uuid4().hex
    project = reconciliation.DBT_PROJECT
    macro = (project / "macros/conciliacion_pagos/publish_azure_reconciliation_mirror.sql").read_text(encoding="utf-8")
    views = (project / "sql/conciliacion_pagos/04_neon_mirror.sql").read_text(encoding="utf-8")
    template = Environment(undefined=StrictUndefined).from_string(macro + "{{ publish_azure_reconciliation_mirror(stage) }}")
    connection = driver.connect("DRIVER={ODBC Driver 18 for SQL Server};SERVER=localhost;DATABASE=tempdb;"
                                "Trusted_Connection=yes;TrustServerCertificate=yes", timeout=6, autocommit=True)
    cursor = connection.cursor()

    def publish(stage, payload):
        """Run each macro in its own batch without leaving the outer test transaction."""
        sql = template.render(stage=stage, target=SimpleNamespace(name="azure_mirror"),
                              env_var=lambda name, *args: "1" if name.endswith("CHUNKS") else json.dumps(payload),
                              statement=lambda *args, caller, **kwargs: caller())
        cursor.execute("exec sp_executesql ?", sql.replace("mirror.", schema + "."))
        while cursor.nextset():
            pass

    def snapshot(key, count):
        """Build a complete invoice, including the explicit empty case."""
        fields = {"Numero_Factura": "A1", "Emisor": "Supplier"}
        status = "projected_items" if count else "empty_items"
        return {"extractions": [dict(extraction_id=key, item_count=count, item_projection=status, extracted_info=[fields] * count)],
                "items": [dict(extraction_id=key, item_number=i + 1, fields=fields) for i in range(count)]}

    try:
        assert cursor.execute("select db_name()").fetchval() == "tempdb"
        cursor.execute("begin transaction")
        cursor.execute("create schema " + schema)
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        publish("invoices", snapshot(first, 5))
        publish("invoices", snapshot(second, 2))
        for batch in re.split(r"(?im)^GO\s*$", views.replace("mirror.", schema + ".").replace("N'mirror'", "N'" + schema + "'")):
            if batch.strip():
                cursor.execute(batch)
        count_sql = f"select count(*) from {schema}.invoice_extraction_items where extraction_id=?"
        for size in (3, 3, 0):
            publish("invoices", snapshot(first, size))
            assert cursor.execute(count_sql, first).fetchval() == size
            assert cursor.execute(count_sql, second).fetchval() == 2
        runs = [dict(id=str(uuid.uuid4()), finished_at="2026-12-24T14:00:00Z", matched=1, review=0, pending=0,
                     unidentified=0, outcomes=[dict(outcome="matched")], is_test=False, mirror_version=1) for _ in range(2)]
        publish("runs", runs[:1])
        runs[0].update(mirror_version=2, outcomes=[dict(outcome="matched", superseded_by_run_id=runs[1]["id"])])
        publish("runs", runs)
        assert cursor.execute(f"select count(*) from {schema}.reconciliation_outcomes").fetchval() == 1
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
