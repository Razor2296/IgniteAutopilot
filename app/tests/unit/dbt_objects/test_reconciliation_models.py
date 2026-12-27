"""Run the reconciliation model fixtures offline and verify the dbt catalog."""

import ast
import csv
import json
import logging
import re
import sqlite3
from collections import Counter
from contextlib import closing

import pytest
import yaml

from .neon_catalog import NeonCatalog, model_config, request_model
from .test_dbt_project import DBT, MODELS, SEEDS, TARGET_FOLDERS, models_in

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
    seeds = [] if folder == "azure_mirror" else yaml.safe_load(properties.read_text(encoding="utf-8"))["seeds"]
    tables = [table for source in sources for table in source["tables"]]
    for item in sources + models + tables + seeds:
        assert isinstance(item.get("description"), str) and item["description"].strip(), item["name"]
    for entity in models + tables + seeds:
        if entity["name"] == request_model().stem:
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
    seeds = [] if folder == "azure_mirror" else yaml.safe_load(properties.read_text(encoding="utf-8"))["seeds"]
    sources = yaml.safe_load((root / "sources.yml").read_text(encoding="utf-8"))["sources"]
    catalog = {obj["name"]: obj for obj in models + seeds if obj["name"] != request_model().stem}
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
        # The legacy outcome view omits the JSON ordinal, so even identical rows are valid.
        if obj.get("config", {}).get("meta", {}).get("grain") == "outcome_without_ordinal":
            assert not keys and folder == "azure_mirror"
        else:
            assert keys, name


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_sql_alias_matches_runtime_dictionary(folder):
    """Keep the SQL alias and materialization consistent with the packaged YAML reader."""
    models = yaml.safe_load((MODELS / folder / "schema.yml").read_text(encoding="utf-8"))["models"]
    aliases = {obj["name"]: obj["config"].get("alias", obj["name"]) for obj in models}
    for path in models_in(folder):
        settings = model_config(path)
        assert settings["alias"] == aliases[path.stem], path
        if path == request_model():
            expected = {"reconciliation_request"}
        elif path.stem.startswith("stg_"):
            expected = {"view", "ephemeral"}
        else:
            expected = {"view"}
        assert settings["materialized"] in expected, path


@pytest.mark.parametrize("folder", TARGET_FOLDERS)
def test_native_unit_coverage(folder):
    """Every view needs synthetic inputs and expected rows that work on an empty test database."""
    views = {path.stem for path in models_in(folder) if path != request_model()}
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
    schema = re.escape(NeonCatalog().schema)
    relations = re.findall(rf"^Table {schema}\.(\w+)", diagram, re.MULTILINE)
    models = yaml.safe_load((NEON / "schema.yml").read_text(encoding="utf-8"))["models"]
    # The request materialization executes an update and never creates a view.
    views = [model["config"].get("alias", model["name"]) for model in models if model["name"] != request_model().stem]
    assert Counter(relations) == Counter(views)


def test_governance_dictionary_matches_current_diagram():
    """Keep ownership, scope and row keys aligned with the current DBML, excluding proposed tables."""
    diagram = (DBT.parents[1] / "docs/dbt/gobernanza/01_actual.dbml").read_text(encoding="utf-8")
    entities = dict(re.findall(r"^Table (\w+\.\w+)[^\n]*\{\n(.*?)^\}", diagram, re.MULTILINE | re.DOTALL))
    governed = {}
    for folder in TARGET_FOLDERS:
        sources = yaml.safe_load((MODELS / folder / "sources.yml").read_text(encoding="utf-8"))["sources"]
        for source in sources:
            for table in source["tables"]:
                schema = source["schema"]
                if schema == "{{ target.schema }}":
                    schema = yaml.safe_load((DBT / "profiles.yml").read_text(encoding="utf-8"))["ignite_dbt"]["outputs"][folder]["schema"]
                name = f"{schema}.{table.get('identifier', table['name'])}"
                if name in entities or folder == "erp" or "governance" in table.get("config", {}).get("meta", {}):
                    governed[name] = table
    catalog = NeonCatalog()
    models = yaml.safe_load((NEON / "schema.yml").read_text(encoding="utf-8"))["models"]
    roles = {"invoice_export", "item_export", "mirror_outcomes"}
    for model in models:
        config = model["config"]
        if config.get("meta", {}).get("runtime_view") in roles:
            governed[f"{catalog.schema}.{config.get('alias', model['name'])}"] = model
    assert len(governed) >= 13
    for name, entity in governed.items():
        assert name in entities, name
        policy = entity["config"]["meta"]["governance"]
        assert policy["owner"] and policy["role"], name
        assert policy["scope"] in {"operacion", "mixto", "sin_clasificar"}, name
        keys = policy["grain"]
        primary = [column["name"] for column in entity["columns"]
                   if column.get("config", {}).get("meta", {}).get("primary_key")]
        assert keys and keys == primary, name
        diagram_keys = re.findall(r"^  (\w+) \S+ \[pk\]", entities[name], re.MULTILINE)
        composite = re.search(r"^    \(([^)]+)\) \[pk\]", entities[name], re.MULTILINE)
        if composite:
            diagram_keys = [key.strip() for key in composite[1].split(",")]
        assert diagram_keys == keys, name


def test_event_delivery_document():
    """Reject missing and misassigned events while allowing retries and documents without events."""
    catalog = NeonCatalog(sqlite=True)
    path = DBT / "tests/conciliacion_pagos/neon/assert_event_delivery_document.sql"
    query = catalog.env.from_string(path.read_text(encoding="utf-8")).render()
    documents = catalog.source("ignite_flow", "documents")
    deliveries = catalog.source("ignite_flow", "event_deliveries")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"create table {documents} (id text, eventgrid_event_id text)")
        db.execute(f"create table {deliveries} (event_id text, document_id text)")
        db.executemany(f"insert into {documents} values (?, ?)",
                       [("a", "latest"), ("b", "older"), ("c", ""), ("d", "missing")])
        db.executemany(f"insert into {deliveries} values (?, ?)", [("latest", "a"), ("older", "a")])
        assert sorted(db.execute(query)) == [("b", "older"), ("d", "missing")]


def offline_cases():
    """Select the SQLite-compatible cases explicitly tagged in the native dbt suite."""
    cases = yaml.safe_load((NEON / "unit_tests.yml").read_text(encoding="utf-8"))["unit_tests"]
    selected = [pytest.param(case, id=case["name"]) for case in cases if "sqlite" in case.get("config", {}).get("tags", [])]
    assert selected, "No offline dbt cases selected"
    return selected


@pytest.mark.parametrize("case", offline_cases())
def test_reconciliation_rows(case):
    """Replay native fixtures without a database service, preserving duplicate row counts."""
    catalog = NeonCatalog(sqlite=True)
    with closing(sqlite3.connect(":memory:")) as db:
        for fixture in case["given"]:
            table = catalog.env.compile_expression(fixture["input"])()
            db.execute(f"create view {table} as {fixture['rows']}")
        expected = case["expect"]["rows"]
        fields = list(expected[0])
        actual = db.execute(f"select {', '.join(fields)} from ({catalog.render(case['model'])})")
        assert Counter(actual) == Counter(tuple(row[key] for key in fields) for row in expected), case["name"]


def test_no_literal_dbt_views_in_reconciliation_fixtures():
    """Keep physical schema names, model names and aliases out of the Python scenarios."""
    catalog = NeonCatalog()
    names = {catalog.schema}
    for folder in TARGET_FOLDERS:
        for model in models_in(folder):
            names.update((model.stem, model_config(model)["alias"]))
    tests = DBT.parent / "tests/unit"
    for path in (tests / "dbt_objects/test_reconciliation_models.py", tests / "dbt_objects/neon_catalog.py",
                 tests / "mcp_servers/conftest.py",
                 tests / "mcp_servers/test_reconciliation_integrity.py", tests / "mcp_servers/test_reconciliation_test_runs.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not names.intersection(re.findall(r"\w+", node.value.lower())), (path, node.lineno)


@pytest.mark.parametrize("status,ready,practice,expected", [
    ("done", True, False, "awaiting_payment"),
    ("done", True, True, "matched"),
    ("failed", True, False, "matched"),
    ("done", False, False, "matched"),
])
def test_current_summary_ranks_the_latest_eligible_invoice(status, ready, practice, expected):
    """Follow two outcomes for one invoice from staging through both real summary views."""
    catalog = NeonCatalog(sqlite=True)
    # Every model is deliberately renamed so an accidental literal in the SQL fails.
    for index, model in enumerate(catalog.models.values()):
        model["config"]["alias"] = f"fixture_view_{index}"
    scenario = catalog.fixture("current_summary")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("jsonb_build_array", -1, lambda *values: json.dumps(values))
        db.executescript(scenario.setup())
        db.execute(scenario.add_run(), (status, ready, practice))
        assert db.execute(scenario.results()).fetchall() == [(expected, 1)]
