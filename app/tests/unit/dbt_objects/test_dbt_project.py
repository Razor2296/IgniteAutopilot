"""dbt_objects: one folder for the reconciliation as code — ERP base script, SQL Server (models/erp) and Neon (models/neon)
models, the stored-procedure macro, profiles without secrets and the helper scripts (static checks, no database)."""

import logging
import re
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

DBT = Path(__file__).resolve().parents[4] / "dbt_objects"
"""The dbt project folder at the repository root."""

MODELS = DBT / "models"
"""Model folders: erp (SQL Server) and neon (Neon)."""

TARGET_FOLDERS = {"erp": "erp", "neon": "neon"}
"""Model folder → the only dbt target it builds on."""


def models_in(folder: str) -> list[Path]:
    """SQL model files of one target folder."""
    return sorted((MODELS / folder).rglob("*.sql"))


def test_project_layout():
    """One folder holds the project, its profiles, runner, ERP scripts, macros, seeds and tests."""
    for item in ("dbt_project.yml", "profiles.yml", "run_dbt.ps1", "README.md", ".gitignore", "sql/01_crear_base_y_datos.sql",
                 "sql/02_ejemplo_nuevas_facturas.sql", "sql/03_consultas_reporte.sql", "macros/crear_procedimientos_erp.sql",
                 "macros/generate_schema_name.sql", "seeds/criterios_cruce.csv", "scripts/Upgrade-SqlEdition.ps1"):
        assert (DBT / item).is_file(), item
    assert sorted(p.name for p in MODELS.iterdir() if p.is_dir()) == ["erp", "neon"]
    ignored = (DBT / ".gitignore").read_text(encoding="utf-8")
    assert "target/" in ignored and "logs/" in ignored


@pytest.mark.parametrize("folder", sorted(TARGET_FOLDERS))
def test_each_model_folder_builds_only_on_its_target(folder):
    """models/erp only on target erp and models/neon only on target neon (models, sources and tests)."""
    project = (DBT / "dbt_project.yml").read_text(encoding="utf-8")
    enabled = f"{folder}:\n      +enabled: \"{{{{ target.name == '{TARGET_FOLDERS[folder]}' }}}}\""
    assert project.count(enabled) == 3, f"{folder} must be enabled per target for models, sources and data_tests"


@pytest.mark.parametrize("folder", sorted(TARGET_FOLDERS))
def test_every_model_is_documented_and_stays_in_its_database(folder):
    """Each model is declared in its folder's schema.yml and only reads sources of its own database."""
    schema = (MODELS / folder / "schema.yml").read_text(encoding="utf-8")
    allowed = ("'erp'",) if folder == "erp" else ("'ignite_flow'", "'ignite'")
    for model in models_in(folder):
        assert f"- name: {model.stem}" in schema, f"{model.stem} is not documented in {folder}/schema.yml"
        sources = re.findall(r"source\((\'[a-z_]+\')", model.read_text(encoding="utf-8"))
        assert all(source in allowed for source in sources), f"{model.stem} reads {sources}"


def test_generic_tests_use_the_arguments_property():
    """dbt 1.12: relationships / accepted_values take their parameters under `arguments:` (no deprecation warnings)."""
    for yml in MODELS.rglob("*.yml"):
        lines = yml.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if re.match(r"^\s*- (relationships|accepted_values):\s*$", line):
                assert lines[index + 1].strip() == "arguments:", f"{yml.name}:{index + 2}"


def test_autopilot_sources_and_report_models_exist():
    """The two sources Autopilot registers, the cross and the reports are dbt models."""
    for model in ("erp/marts/rpt_facturas_para_conciliar.sql", "erp/marts/rpt_movimientos_para_conciliar.sql",
                  "erp/intermediate/int_cruce_conciliacion.sql", "erp/marts/rpt_conciliacion.sql",
                  "erp/marts/rpt_resumen_conciliacion.sql", "erp/marts/rpt_facturas_por_vencer.sql", "erp/marts/rpt_antiguedad_saldos.sql",
                  "neon/marts/rpt_flow_cruce_erp.sql", "neon/marts/rpt_flow_documentos.sql", "neon/marts/rpt_flow_lotes.sql"):
        assert (MODELS / model).is_file(), model


def test_erp_base_has_five_related_tables_and_leaves_views_to_dbt():
    """The base creates the five ap tables with their four foreign keys and sets QUOTED_IDENTIFIER; views are dbt's."""
    sql = (DBT / "sql" / "01_crear_base_y_datos.sql").read_text(encoding="utf-8")
    assert re.findall(r"CREATE TABLE ap\.(\w+)", sql) == ["proveedores", "cuentas_bancarias", "facturas", "movimientos_bancarios", "pagos"]
    assert len(re.findall(r"REFERENCES ap\.\w+", sql)) == 4
    assert "CREATE VIEW" not in sql and sql.index("SET QUOTED_IDENTIFIER ON") < sql.index("CREATE TABLE")


def test_macro_creates_the_procedures_and_reconciles_from_the_dbt_cross():
    """crear_procedimientos_erp generates the seven ap.usp_* procedures; usp_conciliar reads the dbt cross model."""
    macro = (DBT / "macros" / "crear_procedimientos_erp.sql").read_text(encoding="utf-8")
    procedures = re.findall(r"CREATE OR ALTER PROCEDURE ap\.(\w+)", macro)
    assert sorted(procedures) == sorted(["usp_registrar_proveedor", "usp_registrar_factura", "usp_registrar_facturas_lote",
                                         "usp_registrar_movimiento", "usp_registrar_pago", "usp_anular_factura", "usp_conciliar"])
    assert "FROM {{ rpt }}.int_cruce_conciliacion" in macro and "var('esquema_reporte', 'rpt')" in macro


def test_no_secret_lives_in_the_project():
    """SQL Server uses Windows auth through shared memory; Neon credentials come from env (filled from Key Vault)."""
    profiles = (DBT / "profiles.yml").read_text(encoding="utf-8")
    assert "windows_login: true" in profiles and "lpc:localhost" in profiles and "port: 0" in profiles
    assert re.search(r"password:\s*\"\{\{ env_var\('DBT_NEON_PASSWORD'", profiles)
    runner = (DBT / "run_dbt.ps1").read_text(encoding="utf-8")
    assert "az keyvault secret show" in runner and "AUTOPILOT-DATABASE-URL" in runner
    for path in DBT.rglob("*"):
        if path.is_file() and path.suffix in {".yml", ".sql", ".ps1", ".md", ".csv"} and "target" not in path.parts:
            text = path.read_text(encoding="utf-8")
            assert not re.search(r"postgres(ql)?://[^\s'\"{]+:[^\s@'\"]+@", text), f"connection string in {path.name}"
