"""Run the reconciliation model fixtures offline and verify the dbt catalog."""

import csv
import json
import logging
import re
import sqlite3
from collections import Counter
from contextlib import closing

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

from .test_dbt_project import DBT, MACROS, MODELS, SEEDS, TARGET_FOLDERS, models_in

logger = logging.getLogger(__name__)

NEON = MODELS / "neon"
"""PostgreSQL models and their native dbt fixtures."""


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_data_dictionary(folder):
    """Require descriptions and column types in the dictionary and check seed headers."""
    root = MODELS / folder
    models = yaml.safe_load((root / "schema.yml").read_text(encoding="utf-8"))["models"]
    sources = yaml.safe_load((root / "sources.yml").read_text(encoding="utf-8"))["sources"]
    seed_dir = SEEDS if folder == "erp" else SEEDS / folder
    properties = root / "metadata/seed_properties.yml" if folder == "erp" else seed_dir / "schema.yml"
    seeds = yaml.safe_load(properties.read_text(encoding="utf-8"))["seeds"]
    tables = [table for source in sources for table in source["tables"]]
    for item in sources + models + tables + seeds:
        assert isinstance(item.get("description"), str) and item["description"].strip(), item["name"]
    for entity in models + tables + seeds:
        if entity["name"] == "int_ejecutar_conciliacion":
            continue  # This materialization updates a request and exposes no result columns.
        columns = entity.get("columns", [])
        assert columns and len({col["name"] for col in columns}) == len(columns), entity["name"]
        for col in columns:
            for field in ("data_type", "description"):
                assert isinstance(col.get(field), str) and col[field].strip(), (entity["name"], col["name"], field)
    assert {seed["name"] for seed in seeds} == {path.stem for path in seed_dir.glob("*.csv")}
    for seed in seeds:
        with (seed_dir / (seed["name"] + ".csv")).open(encoding="utf-8-sig", newline="") as handle:
            assert [col["name"] for col in seed["columns"]] == next(csv.reader(handle)), seed["name"]


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_dictionary_relationships(folder):
    """Resolve each logical foreign key and compare it to its dbt relationships test."""
    root = MODELS / folder
    properties = root / "metadata/seed_properties.yml" if folder == "erp" else SEEDS / folder / "schema.yml"
    models = yaml.safe_load((root / "schema.yml").read_text(encoding="utf-8"))["models"]
    seeds = yaml.safe_load(properties.read_text(encoding="utf-8"))["seeds"]
    sources = yaml.safe_load((root / "sources.yml").read_text(encoding="utf-8"))["sources"]
    catalog = {obj["name"]: obj for obj in models + seeds if obj["name"] != "int_ejecutar_conciliacion"}
    catalog.update({f"{src['name']}.{table['name']}": table for src in sources for table in src["tables"]})
    for name, obj in catalog.items():
        keys = []
        for col in obj["columns"]:
            meta = col.get("config", {}).get("meta", {})
            if meta.get("primary_key") or meta.get("conditional_key"):
                keys.append(col["name"])
            checks = [test["relationships"]["arguments"] for test in col.get("data_tests", [])
                      if isinstance(test, dict) and "relationships" in test]
            assert bool(checks) == bool(meta.get("foreign_key")), (name, col["name"])
            if not checks:
                continue
            assert ("referenced_model" in meta) != ("referenced_source" in meta)
            parent = meta.get("referenced_model") or meta["referenced_source"]
            field = meta["referenced_column"]
            columns = {item["name"]: item for item in catalog[parent]["columns"]}
            assert field in columns, (name, parent, field)
            if "referenced_source" in meta:
                source, table = parent.split(".")
                target = f"source('{source}', '{table}')"
            else:
                target = f"ref('{parent}')"
            if columns[field]["data_type"] == "uuid" and col["data_type"] == "text":
                field = f"cast({field} as text)"
            assert checks == [{"to": target, "field": field}], (name, col["name"])
        assert keys, name


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_sql_alias_matches_runtime_dictionary(folder):
    """Keep the SQL alias and materialization consistent with the packaged YAML reader."""
    models = yaml.safe_load((MODELS / folder / "schema.yml").read_text(encoding="utf-8"))["models"]
    aliases = {obj["name"]: obj["config"].get("alias", obj["name"]) for obj in models}
    for path in models_in(folder):
        header, end, _ = path.read_text(encoding="utf-8").partition("}}")
        assert header.startswith("{{ config(") and end, path
        settings = {}
        Environment(undefined=StrictUndefined).from_string(header + end).render(
            config=settings.update, var=lambda key, default: default)
        assert settings["alias"] == aliases[path.stem], path
        expected = "reconciliation_request" if path.stem == "int_ejecutar_conciliacion" else "view"
        assert settings["materialized"] == expected, path


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_native_unit_coverage(folder):
    """Every view needs synthetic inputs and expected rows that work on an empty test database."""
    views = {path.stem for path in models_in(folder) if path.stem != "int_ejecutar_conciliacion"}
    covered = set()
    path = MODELS / folder / "unit_tests.yml"
    for case in yaml.safe_load(path.read_text(encoding="utf-8"))["unit_tests"]:
        assert case["given"] and case["expect"]["rows"], case["name"]
        for fixture in case["given"]:
            # SQL inputs carry their own column types without reading deployed parent relations.
            assert fixture.get("format") == "sql" and fixture["rows"].strip(), case["name"]
        covered.add(case["model"])
    assert covered == views


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_model_classification(folder):
    """Every model has one purpose and staging inputs live under that purpose."""
    entries = yaml.safe_load((MODELS / folder / "schema.yml").read_text(encoding="utf-8"))["models"]
    models = models_in(folder)
    assert Counter(entry["name"] for entry in entries) == Counter(path.stem for path in models)
    tags = {entry["name"]: set(entry["config"]["tags"]) for entry in entries}
    for path in models:
        parts = path.relative_to(MODELS / folder).parts
        purpose = tags[path.stem] & {"business", "metadata"}
        assert len(purpose) == 1, path
        if folder == "erp":
            assert purpose == {"business"}, path
        if path.stem.startswith("stg_"):
            assert parts[:-1] == (next(iter(purpose)), "staging"), path
        if parts[0] in {"business", "metadata"}:
            assert purpose == {parts[0]}, path


def test_operation_diagram_covers_neon_views():
    """Keep the documented reporting relations synchronized with deployed view names."""
    diagram = (DBT.parents[1] / "docs/dbt/operacion.dbml").read_text(encoding="utf-8")
    relations = re.findall(r"^Table rpt_conciliacion\.(\w+)", diagram, re.MULTILINE)
    models = yaml.safe_load((NEON / "schema.yml").read_text(encoding="utf-8"))["models"]
    # The request materialization executes an update and never creates a view.
    views = [model["config"].get("alias", model["name"]) for model in models if model["name"] != "int_ejecutar_conciliacion"]
    assert Counter(relations) == Counter(views)


def render_model(name, **macros):
    """Render the actual model using local table names and SQLite's text storage for UUIDs."""
    path, = NEON.rglob(name + ".sql")
    template = Environment(undefined=StrictUndefined).from_string(path.read_text(encoding="utf-8"))
    return template.render(config=lambda **_: "", ref=lambda table: table, source=lambda schema, table: table,
                           **macros).replace("::text", "")


@pytest.mark.parametrize("model", [
    "rpt_flow_resumen_historico", "rpt_flow_resumen_vigente", "int_flow_publication_dependencies",
])
def test_reconciliation_rows(model):
    """Replay native fixtures without a database service, preserving duplicate row counts."""
    cases = yaml.safe_load((NEON / "unit_tests.yml").read_text(encoding="utf-8"))["unit_tests"]
    selected = [case for case in cases if case["model"] == model]
    assert selected, model
    for case in selected:
        with closing(sqlite3.connect(":memory:")) as db:
            for fixture in case["given"]:
                table = re.fullmatch(r"(?:ref\(|source\('ignite_flow', )'(\w+)'\)", fixture["input"])[1]
                db.execute(f"create view {table} as {fixture['rows']}")
            expected = case["expect"]["rows"]
            fields = list(expected[0])
            actual = db.execute(f"select {', '.join(fields)} from ({render_model(model)})")
            assert Counter(actual) == Counter(tuple(row[key] for key in fields) for row in expected), case["name"]


@pytest.mark.parametrize("status,ready,practice,expected", [
    ("done", True, False, "awaiting_payment"),
    ("done", True, True, "matched"),
    ("failed", True, False, "matched"),
    ("done", False, False, "matched"),
])
def test_current_summary_ranks_the_latest_eligible_invoice(status, ready, practice, expected):
    """Follow two outcomes for one invoice from staging through both real summary views."""
    states = Environment(undefined=StrictUndefined).from_string((MACROS / "estado_negocio.sql").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("jsonb_build_array", -1, lambda *values: json.dumps(values))
        db.executescript("""
            create table reconciliation_runs(id, started_at, finished_at, status, report_ready, es_prueba,
                matched, review, pending, unidentified, report_path);
            create table reconciliation_matches(id, run_id, outcome, invoice_document_id, score, invoice_number,
                invoice_total, payment_amount, payment_reference, reasons, payment_document_id, invoice_source_id,
                payment_source_id, details, superseded_by_run_id);
            create table int_flow_factura_versiones(documento_original_id, documento_version_id, factura_original,
                extraction_revision, extraido_en, es_version_vigente);
            create table int_flow_calidad_extraccion(document_id, motivo_calidad);
            create table stg_flow__documentos(documento_id, archivo);
            create table stg_flow__fuentes(fuente_id, etiqueta);
            insert into reconciliation_runs values (1, 10, 11, 'done', true, false, 1, 0, 0, 0, null);
            insert into reconciliation_matches(id, run_id, outcome, invoice_document_id, details)
                values (1, 1, 'matched', 42, '{}'), (2, 2, 'pending', 42, '{}');
        """)
        db.execute("insert into reconciliation_runs values (2, 20, 21, ?, ?, ?, 0, 0, 1, 0, null)", (status, ready, practice))
        for name in ("stg_flow__cruces", "rpt_flow_cruce_erp", "rpt_flow_resumen_historico", "rpt_flow_resumen_vigente"):
            sql = render_model(name, estado_negocio=states.module.estado_negocio, rpt_text=lambda en, es: f"'{en}'")
            db.execute(f"create view {name} as {sql}")
        assert db.execute("select estado, resultados from rpt_flow_resumen_vigente").fetchall() == [(expected, 1)]
