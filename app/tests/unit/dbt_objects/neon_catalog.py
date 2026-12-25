"""Resolve the Neon project's fixture references on SQLite and disposable PostgreSQL."""

import logging
import re
from functools import cache
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

logger = logging.getLogger(__name__)

PROJECT = Path(__file__).resolve().parents[3] / "dbt_objects"
"""Root of the same project used by the dbt CLI."""


def identifier(value):
    """Reject unexpected identifiers before using names from the project in fixture SQL."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value):
        raise ValueError(f"Invalid fixture identifier: {value}")
    return value


@cache
def model_config(path):
    """Read the leading dbt config without evaluating the model query."""
    header, end, _ = path.read_text(encoding="utf-8").partition("}}")
    assert header.startswith("{{ config(") and end, path
    settings = {}
    Environment(undefined=StrictUndefined).from_string(header + end).render(
        config=settings.update, var=lambda key, default: default)
    return settings


@cache
def request_model():
    """Identify the one request operation by materialization, independently of its name."""
    root = PROJECT / "models" / "conciliacion_pagos" / "neon"
    path, = (p for p in root.rglob("*.sql") if model_config(p)["materialized"] == "reconciliation_request")
    return path


class NeonCatalog:
    """Bind test templates and real model SQL to the same relations."""

    def __init__(self, *, sqlite=False):
        """Read target schema, aliases and source identifiers from dbt properties."""
        project = yaml.safe_load((PROJECT / "dbt_project.yml").read_text(encoding="utf-8"))
        case = "conciliacion_pagos"
        root = PROJECT / "models" / case / "neon"
        self.sqlite = sqlite
        self.schema = identifier(project["models"][project["name"]][case]["neon"]["+schema"])
        self.models = {m["name"]: m for m in yaml.safe_load((root / "schema.yml").read_text(encoding="utf-8"))["models"]}
        self.paths = {path.stem: path for path in root.rglob("*.sql")}
        sources = yaml.safe_load((root / "sources.yml").read_text(encoding="utf-8"))["sources"]
        self.sources = {(s["name"], t["name"]): (s.get("schema", s["name"]), t.get("identifier", t["name"]))
                        for s in sources for t in s["tables"]}
        fixtures = PROJECT / "tests" / case / "neon" / "fixtures"
        self.env = Environment(loader=FileSystemLoader(fixtures), undefined=StrictUndefined)
        self.env.globals.update(ref=self.ref, source=self.source, install=self.install, config=lambda **_: "",
                                var=project["vars"].get, report_schema=self.schema)
        for file in ("comunes/report_language.sql", f"{case}/estado_negocio.sql"):
            macros = self.env.from_string((PROJECT / "macros" / file).read_text(encoding="utf-8")).module
            self.env.globals.update({key: value for key, value in vars(macros).items() if not key.startswith("_")})

    def relation(self, schema, name):
        """Keep source namespaces distinct when SQLite uses one in-memory database."""
        separator = "__" if self.sqlite else "."
        return identifier(schema) + separator + identifier(name)

    def ref(self, model):
        """Resolve a logical dbt ref using the configured schema and alias."""
        config = self.models[model]["config"]
        return self.relation(config.get("schema", self.schema), config.get("alias", model))

    def source(self, schema, table):
        """Resolve a logical source from sources.yml."""
        return self.relation(*self.sources[schema, table])

    def render(self, model):
        """Render the actual SQL, adapting UUID text casts and Unicode literals for SQLite."""
        query = self.env.from_string(self.paths[model].read_text(encoding="utf-8")).render()
        return re.sub(r"\bN'", "'", query.replace("::text", "")) if self.sqlite else query

    def install(self, model):
        """Build a view definition from a model selected by the SQL fixture."""
        verb = "create" if self.sqlite else "create or replace"
        return f"{verb} view {self.ref(model)} as {self.render(model)}"

    def fixture(self, name):
        """Load named statements from a test-only Jinja SQL template."""
        return self.env.get_template(name + ".sql.jinja").module
