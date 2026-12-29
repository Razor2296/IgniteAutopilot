"""Run reconciliation regressions against the dbt SQL in an isolated PostgreSQL test database."""

import json
import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
import yaml
from jinja2 import Environment, StrictUndefined
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from mcp_servers.business.conciliacion_pagos import flow_store, foundry_reconciliation, reconciliation

from ..dbt_objects.neon_catalog import request_model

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


@pytest.fixture(scope="module")
def rules_database(reconciliation_dsn):
    """Install the production model SQL and roll it back after the tests.

    Raises:
        OSError: The dbt project files cannot be read.
        psycopg.Error: The local test database or the SQL rules failed.
    """
    project = Path(__file__).resolve().parents[3] / "dbt_objects"
    variables = yaml.safe_load((project / "dbt_project.yml").read_text(encoding="utf-8"))["vars"]
    macro = project / "macros" / "conciliacion_pagos" / "instalar_reglas_flujo_neon.sql"
    environment = Environment(undefined=StrictUndefined)
    template = environment.from_string(macro.read_text(encoding="utf-8").split("{% materialization", 1)[0])
    rules = template.make_module({"var": variables.__getitem__, "modules": SimpleNamespace(re=re)})
    environment.globals["reconciliation_function"] = rules.reconciliation_function
    model_path = request_model()
    model = environment.from_string(model_path.read_text(encoding="utf-8"))
    with psycopg.connect(reconciliation_dsn, row_factory=dict_row) as connection:
        connection.execute(reconciliation.REQUEST_SCHEMA_SQL)
        # The real dbt CLI uses an independent connection and must see this handoff table.
        connection.commit()
        connection.execute(rules.instalar_reglas_flujo_neon_sql())
        try:
            yield connection, model, variables
        finally:
            connection.rollback()


@pytest.fixture
def reconciliation_sql(rules_database, monkeypatch):
    """Execute the compiled dbt request SQL locally while replacing only the CLI launch."""
    connection, model, variables = rules_database

    def run_model(request_id):
        """Render and execute the request model in the fixture transaction.

        Raises:
            psycopg.Error: The model SQL cannot be executed.
        """
        sql = model.render(
            config=lambda **_: "", source=lambda schema, table: f"{schema}.{table}",
            var={**variables, "reconciliation_request_id": request_id}.get,
            modules=SimpleNamespace(re=re), tojson=json.dumps,
        )
        connection.execute(sql)

    monkeypatch.setattr(flow_store, "connect", lambda **_: nullcontext(connection))
    monkeypatch.setattr(reconciliation, "_run_dbt_model", run_model)
    return connection
