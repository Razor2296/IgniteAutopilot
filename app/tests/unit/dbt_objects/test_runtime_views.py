"""Check the dbt contract used by the Neon flow and publication queries."""

import ast
import logging
import re
import shutil
from pathlib import Path

import pytest
import yaml

from mcp_servers.business import flow_store

logger = logging.getLogger(__name__)


def test_runtime_roles():
    """Every view needed by a runtime query has a dbt role."""
    assert set(flow_store._runtime_views()) == {
        "invoice_versions", "mirror_outcomes", "invoice_export", "item_export", "publishable_runs", "publication_dependencies",
    }


@pytest.mark.parametrize("alias", ["new_snapshot", "invalid;name", "other.schema"])
def test_runtime_view_alias(tmp_path, monkeypatch, alias):
    """Resolve configured aliases and reject unsafe identifiers or missing roles."""
    root = tmp_path / "dbt_objects"
    models = root / "models" / "conciliacion_pagos" / "neon"
    models.mkdir(parents=True)
    (root / "dbt_project.yml").write_text("name: demo\nmodels: {demo: {conciliacion_pagos: {neon: {'+schema': reports}}}}")
    (models / "schema.yml").write_text(
        f"models:\n  - name: example\n    config:\n      alias: '{alias}'\n      meta: {{runtime_view: snapshot}}\n"
    )
    monkeypatch.setattr(flow_store, "APP_DIR", tmp_path)
    flow_store._runtime_views.cache_clear()
    try:
        if alias == "new_snapshot":
            assert flow_store.dbt_query("from {{ runtime_view(snapshot) }} where id = %s") == "from reports.new_snapshot where id = %s"
            with pytest.raises(KeyError):
                flow_store.dbt_query("from {{ runtime_view(missing) }}")
        else:
            with pytest.raises(ValueError):
                flow_store.dbt_query("from {{ runtime_view(snapshot) }}")
    finally:
        flow_store._runtime_views.cache_clear()


def test_runtime_statements():
    """Each execute call uses a registered SQL statement or the bundled schema bootstrap."""
    keys = set()
    for module in ("flow_store.py", "reconciliation_mirror.py"):
        tree = ast.parse(Path(flow_store.__file__).with_name(module).read_text(encoding="utf-8"))
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or getattr(call.func, "attr", None) not in {"execute", "executemany"}:
                continue
            query = call.args[0]
            if isinstance(query, ast.Name):
                assert module == "flow_store.py"
                assert query.id == "SCHEMA_SQL"
                continue
            assert isinstance(query, ast.Call) and query.func.id == "runtime_sql"
            key = query.args[0].value
            keys.add(key)
            assert "{{" not in flow_store.runtime_sql(key)
    assert keys == set(flow_store._runtime_statements())


@pytest.mark.parametrize("module", ["flow_store.py", "reconciliation_mirror.py", "reconciliation.py"])
def test_no_hardcoded_relations(module):
    """Reject embedded view names, including unqualified names and the bootstrap view."""
    source = Path(flow_store.__file__).with_name(module).read_text(encoding="utf-8")
    models = flow_store.APP_DIR / "dbt_objects" / "models" / "conciliacion_pagos"
    names = {path.stem for path in models.rglob("*.sql")}
    names.update(view.split(".")[1] for view in flow_store._runtime_views().values())
    names.update({"v_batch_summary", "latest_invoices", "latest_invoice_items", "reconciliation_outcomes"})
    literals = [node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    for value in literals:
        assert not names.intersection(re.findall(r"\w+", value.lower())), value
        assert not re.search(r"\b(?:ignite_flow|ignite|mirror|rpt_conciliacion|rpt)\s*\.", value, re.I), value


def test_view_binding_preserves_parameters_and_json():
    """Resolve only the explicit role marker, even in SQL with JSON and named arguments."""
    suffix = " where id = %(id)s and details <> '{}'::jsonb"
    query = flow_store.dbt_query("select * from {{ runtime_view(invoice_versions) }}" + suffix)
    assert query == "select * from " + flow_store._runtime_views()["invoice_versions"] + suffix


def test_rule_identifiers_are_configured_only_in_dbt_properties():
    """Prevent physical rule schema, trigger and function names leaking back into SQL."""
    root = flow_store.APP_DIR / "dbt_objects"
    objects = yaml.safe_load((root / "dbt_project.yml").read_text(encoding="utf-8"))["vars"]["reconciliation_objects"]
    names = {objects["schema"], objects["trigger"], objects["operation_check"], *objects["functions"].values()}
    for folder in ("models", "macros", "sql/conciliacion_pagos/runtime"):
        for path in (root / folder).rglob("*.sql"):
            sql = path.read_text(encoding="utf-8")
            assert objects["schema"] not in sql, path
            assert not names.intersection(re.findall(r"\b([a-z_][a-z0-9_]*)\s*\(", sql.lower())), path


def test_rule_binding_rejects_invalid_names(tmp_path, monkeypatch):
    """Reject identifiers that could inject SQL through the deployment configuration."""
    project = tmp_path / "dbt_objects"
    properties = Path("models/conciliacion_pagos/neon/sources.yml")
    (project / properties).parent.mkdir(parents=True)
    source = flow_store.APP_DIR / "dbt_objects"
    shutil.copyfile(source / properties, project / properties)
    settings = yaml.safe_load((source / "dbt_project.yml").read_text(encoding="utf-8"))
    settings["vars"]["reconciliation_objects"]["functions"]["dispatch"] = "bad.name"
    (project / "dbt_project.yml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    monkeypatch.setattr(flow_store, "APP_DIR", tmp_path)
    with pytest.raises(ValueError, match="Invalid reconciliation identifier"):
        flow_store._runtime_rules.__wrapped__()


def test_session_search_path():
    """Preserve the Neon session contract in the packaged database resource."""
    assert flow_store.runtime_sql("configure_session") == "select set_config('search_path', 'ignite_flow,ignite,public,extensions', false)"


def test_installer_sql_resources(tmp_path, monkeypatch):
    """Resolve every query from a clean copy of only the dbt resources bundled for desktop."""
    project = flow_store.APP_DIR / "dbt_objects"
    installer = (project.parents[1] / "packaging" / "build_installer.ps1").read_text(encoding="utf-8")
    bundle = tmp_path / "dbt_objects"
    bundle.mkdir()
    for relative in ("dbt_project.yml", "models", "sql/conciliacion_pagos"):
        assert "dbt_objects/" + relative + "');dbt_objects" in installer.replace("\\", "/")
        if (project / relative).is_dir():
            shutil.copytree(project / relative, bundle / relative)
        else:
            shutil.copyfile(project / relative, bundle / relative)
    expected = {key: flow_store.runtime_sql(key) for key in flow_store._runtime_statements()}
    monkeypatch.setattr(flow_store, "APP_DIR", tmp_path)
    monkeypatch.setattr(flow_store, "FLOW_DBT_SQL_DIR", bundle / "sql" / "conciliacion_pagos")
    flow_store._runtime_views.cache_clear()
    try:
        packaged = flow_store._runtime_statements.__wrapped__()
        assert {key: flow_store.dbt_query(sql) for key, sql in packaged.items()} == expected
    finally:
        flow_store._runtime_views.cache_clear()


@pytest.mark.parametrize("statement", ["", "select 1\n-- name: example\nselect 2"])
def test_invalid_runtime_catalog(tmp_path, monkeypatch, statement):
    """Reject empty statements and duplicate keys before executing SQL."""
    folder = tmp_path / "runtime"
    folder.mkdir()
    (folder / "flow_store.sql").write_text("-- name: example\n" + statement, encoding="utf-8")
    monkeypatch.setattr(flow_store, "FLOW_DBT_SQL_DIR", tmp_path)
    with pytest.raises(ValueError, match="Invalid runtime statement"):
        flow_store._runtime_statements.__wrapped__()
