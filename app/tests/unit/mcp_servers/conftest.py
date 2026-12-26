"""Run reconciliation regressions against the dbt SQL in an isolated PostgreSQL test database."""

import json
import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path

import psycopg
import pytest
import yaml
from jinja2 import Environment, StrictUndefined
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from mcp_servers.business import flow_store, foundry_reconciliation

from ..dbt_objects.neon_catalog import NeonCatalog, request_model

logger = logging.getLogger(__name__)

RECONCILIATION_TEST_DSN_ENV = "RECONCILIATION_TEST_DSN"
"""Connection string for the disposable local PostgreSQL database used by rule tests."""


@pytest.fixture(autouse=True)
def foundry_review_off(monkeypatch):
    """Keep the real Foundry advisor out of unit tests; a test that needs it enables the flag itself."""
    monkeypatch.setenv(foundry_reconciliation.FOUNDRY_REVIEW_ENABLED_ENV, "false")


@pytest.fixture(scope="module")
def reconciliation_dsn():
    """Return the disposable local database URL for reconciliation tests."""
    dsn = os.getenv(RECONCILIATION_TEST_DSN_ENV)
    if not dsn:
        pytest.skip(f"Set {RECONCILIATION_TEST_DSN_ENV} to run the PostgreSQL rule tests")
    params = conninfo_to_dict(dsn)
    if params.get("host") != "127.0.0.1" or params.get("dbname") != "autopilot_test":
        pytest.fail(f"{RECONCILIATION_TEST_DSN_ENV} must point to the local autopilot_test database")
    return dsn


def render_rules(variables):
    """Render the same deployment SQL used by the custom dbt materialization."""
    project = Path(__file__).resolve().parents[3] / "dbt_objects"
    macro = project / "macros" / "conciliacion_pagos" / "instalar_reglas_flujo_neon.sql"
    environment = Environment(undefined=StrictUndefined, extensions=["jinja2.ext.do"])
    template = environment.from_string(macro.read_text(encoding="utf-8").split("{% materialization", 1)[0])
    rules = template.make_module({"var": variables.__getitem__, "tojson": json.dumps, "modules": {"re": re}})
    catalog = NeonCatalog()
    model = environment.from_string(request_model().read_text(encoding="utf-8")).render(
        config=lambda **_: "", source=catalog.source, reconciliation_function=rules.reconciliation_function, var=variables.get, tojson=json.dumps,
    )
    queue = variables["reconciliation_objects"]["queue"]
    relation = catalog.source(queue["source"], queue["table"])
    return rules.publicar_reglas_sql(model, relation, *relation.split("."))


@pytest.fixture
def deploy_rules(reconciliation_sql):
    """Temporarily deploy changed dbt settings in a rollback-only transaction."""
    with reconciliation_sql.transaction(force_rollback=True):
        yield lambda settings: reconciliation_sql.execute(render_rules(settings))


@pytest.fixture(scope="module")
def rules_database(reconciliation_dsn):
    """Install the production model SQL and roll it back after the tests.

    Raises:
        OSError: The dbt project files cannot be read.
        psycopg.Error: The local test database or the SQL rules failed.
    """
    project = Path(__file__).resolve().parents[3] / "dbt_objects"
    variables = yaml.safe_load((project / "dbt_project.yml").read_text(encoding="utf-8"))["vars"]
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as connection:
        connection.execute(render_rules(variables))
        connection.commit()
        try:
            yield connection
        finally:
            connection.rollback()


@pytest.fixture
def reconciliation_sql(rules_database, monkeypatch):
    """Use the published SQL contract on a disposable local database."""
    monkeypatch.setattr(flow_store, "connect", lambda **_: nullcontext(rules_database))
    return rules_database
