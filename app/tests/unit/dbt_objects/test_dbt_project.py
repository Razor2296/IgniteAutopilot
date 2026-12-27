"""dbt_objects: business use cases as code, one folder per use case in models/, macros/, seeds/, tests/ and sql/ (shared
macros in macros/comunes). The first use case, conciliacion_pagos: ERP base script, SQL Server (erp) and Neon (neon)
models, keys and stored procedures, profiles without secrets and the helper scripts (static checks, no database)."""

import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, StrictUndefined

logger = logging.getLogger(__name__)

DBT = Path(__file__).resolve().parents[3] / "dbt_objects"
"""The dbt project folder, app/dbt_objects."""

USE_CASES = ("conciliacion_pagos",)
"""Use-case folders; each one exists in models/, macros/, seeds/, tests/ and sql/."""

USE_CASE_DIRS = ("models", "macros", "seeds", "tests", "sql")
"""Directories split per use case."""

SHARED_MACROS = DBT / "macros" / "comunes"
"""Macros every use case shares (schema names, report language, natural-key test)."""

MODELS = DBT / "models" / "conciliacion_pagos"
"""Payment reconciliation models: erp (SQL Server) and neon (Neon)."""

MACROS = DBT / "macros" / "conciliacion_pagos"
"""Payment reconciliation macros (ERP keys, Neon rules, and the Azure SQL mirror)."""

SEEDS = DBT / "seeds" / "conciliacion_pagos"
"""Payment reconciliation reference data."""

SQL = DBT / "sql" / "conciliacion_pagos"
"""Payment reconciliation scripts (ERP base, example, report queries)."""

TARGET_FOLDERS = {"erp": "erp", "neon": "neon", "azure_mirror": "azure_mirror"}
"""Model folder → the only dbt target it builds on."""


def models_in(folder: str) -> list[Path]:
    """SQL model files of one target folder."""
    return sorted((MODELS / folder).rglob("*.sql"))


def test_project_layout():
    """One project; every use case has its own folder in each split directory, the roots hold nothing loose, and the
    shared macros live in macros/comunes."""
    for item in ("dbt_project.yml", "profiles.yml", "run_dbt.ps1", "README.md", ".gitignore", "scripts/Upgrade-SqlEdition.ps1"):
        assert (DBT / item).is_file(), item
    for directory in USE_CASE_DIRS:
        root = DBT / directory
        assert not [p.name for p in root.iterdir() if p.is_file()], f"loose files in {directory}/"
        folders = {p.name for p in root.iterdir() if p.is_dir()} - {"comunes"}
        assert folders == set(USE_CASES), f"{directory}/ has {sorted(folders)}"
    assert sorted(p.name for p in SHARED_MACROS.glob("*.sql")) == ["generate_schema_name.sql", "report_language.sql", "unique_combination.sql"]
    for item in ("01_crear_base_y_datos.sql", "02_ejemplo_nuevas_facturas.sql", "03_consultas_reporte.sql"):
        assert (SQL / item).is_file(), item
    assert sorted(p.name for p in MACROS.glob("*.sql")) == [
        "crear_llaves_erp.sql", "crear_procedimientos_erp.sql", "estado_negocio.sql",
        "instalar_reglas_flujo_neon.sql", "publish_azure_reconciliation_mirror.sql",
        "registrar_fuentes_e2e_neon.sql",
    ]
    assert sorted(p.name for p in SEEDS.glob("*.csv")) == ["criterios_cruce.csv", "palabras_gasto_bancario.csv"]
    assert sorted(p.name for p in MODELS.iterdir() if p.is_dir()) == sorted(TARGET_FOLDERS)
    ignored = (DBT / ".gitignore").read_text(encoding="utf-8")
    assert "target/" in ignored and "logs/" in ignored


def test_every_use_case_is_configured():
    """dbt_project.yml has a block per use case for models, sources, seeds and data_tests (project ignite_dbt)."""
    project = (DBT / "dbt_project.yml").read_text(encoding="utf-8")
    assert "name: ignite_dbt" in project and "profile: ignite_dbt" in project
    assert (DBT / "profiles.yml").read_text(encoding="utf-8").count("ignite_dbt:") == 1
    for use_case in USE_CASES:
        assert project.count(f"  {use_case}:\n") == 4, use_case


@pytest.mark.parametrize("folder", sorted(TARGET_FOLDERS))
def test_each_model_folder_builds_only_on_its_target(folder):
    """models/conciliacion_pagos/erp only on target erp and .../neon only on target neon (models, sources and tests)."""
    project = (DBT / "dbt_project.yml").read_text(encoding="utf-8")
    enabled = re.findall(rf"{folder}:\n\s+\+enabled: \"\{{\{{ target\.name == '{TARGET_FOLDERS[folder]}' \}}\}}\"", project)
    expected_targets = 4 if folder == "neon" else 3
    assert len(enabled) == expected_targets, f"{folder} target-specific config count changed"


@pytest.mark.parametrize("folder", sorted(TARGET_FOLDERS))
def test_every_model_is_documented_and_stays_in_its_database(folder):
    """Each model is declared in its folder's schema.yml and only reads sources of its own database."""
    schema = (MODELS / folder / "schema.yml").read_text(encoding="utf-8")
    allowed = {"erp": ("'erp'",), "neon": ("'ignite_flow'", "'ignite'"), "azure_mirror": ("'mirror'",)}[folder]
    for model in models_in(folder):
        assert f"- name: {model.stem}" in schema, f"{model.stem} is not documented in {folder}/schema.yml"
        sources = re.findall(r"source\((\'[a-z_]+\')", model.read_text(encoding="utf-8"))
        assert all(source in allowed for source in sources), f"{model.stem} reads {sources}"


def test_azure_views_match_standalone_installation():
    """Keep the SSMS bootstrap and the dbt definitions equivalent under the default names."""
    bootstrap = (SQL / "04_neon_mirror.sql").read_text(encoding="utf-8")
    definitions = dict(re.findall(r"CREATE OR ALTER VIEW mirror\.(\w+) AS\n(.*?);\nGO", bootstrap, re.DOTALL))
    env = Environment(undefined=StrictUndefined)
    env.globals.update(config=lambda **kwargs: "", ref=lambda name: "mirror." + name,
                       source=lambda namespace, name: namespace + "." + name)
    models = {path.stem: env.from_string(path.read_text(encoding="utf-8")).render().strip()
              for path in models_in("azure_mirror")}
    assert models == definitions


def test_macros_bind_relations_through_dbt():
    """Reject physical table names in executable macro SQL, including migration operations."""
    for path in MACROS.rglob("*.sql"):
        code = re.sub(r"{#.*?#}", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        assert not re.search(r"\b(?:ap|mirror|ignite_flow|rpt_conciliacion|rpt)\.\w+", code), path


def test_erp_operations_follow_renamed_relations():
    """Render keys and procedure bodies without sending DDL to a database."""
    statements = []

    class Relation(str):
        """Represent a source whose physical name differs from its logical name."""

        schema = "tenant"
        """Alternate schema for testing procedure ownership."""

        def include(self, *, database):
            """DDL must be scoped to the connected database."""
            assert database is False
            return self

    env = Environment(undefined=StrictUndefined, extensions=["jinja2.ext.do"])
    sql = "\n".join((MACROS / file).read_text(encoding="utf-8")
                    for file in ("crear_llaves_erp.sql", "crear_procedimientos_erp.sql"))
    env.from_string(sql + "{{ crear_procedimientos_erp() }}").render(
        source=lambda namespace, name: Relation("tenant.raw_" + name), ref=lambda name: "reports.v_" + name,
        adapter=SimpleNamespace(quote=lambda name: f"[{name}]"), target=SimpleNamespace(database="fixture"),
        run_query=statements.append, var=lambda name: 0.01, log=lambda *args, **kwargs: "")
    rendered = "\n".join(statements)
    assert rendered.count("CREATE OR ALTER PROCEDURE [tenant].") == 7
    assert "ALTER TABLE tenant.raw_pagos" in rendered
    assert "FROM reports.v_int_cruce_conciliacion" in rendered
    assert "JOIN tenant.raw_movimientos_bancarios" in rendered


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


def test_e2e_neon_seeds_are_isolated_and_reconciliation_ready():
    """Synthetic E2E rows are loaded only to a dedicated Neon schema and can be registered as Autopilot sources."""
    project = (DBT / "dbt_project.yml").read_text(encoding="utf-8")
    seeds = DBT / "seeds" / "conciliacion_pagos" / "neon"
    assert "+schema: autopilot_e2e" in project
    assert "+enabled: \"{{ target.name == 'neon' }}\"" in project
    assert sorted(path.name for path in seeds.glob("*.csv")) == ["e2e_facturas.csv", "e2e_pagos.csv"]
    assert (DBT / "tests" / "conciliacion_pagos" / "neon" / "e2e_source_pairs.sql").is_file()
    macro = (MACROS / "registrar_fuentes_e2e_neon.sql").read_text(encoding="utf-8")
    assert "target.name != 'neon'" in macro and "source('ignite_flow', 'reconciliation_sources')" in macro
    assert "ref('e2e_facturas')" in macro and "ref('e2e_pagos')" in macro
    assert "'neon:' ~ seed.schema ~ '.' ~ seed.identifier" in macro
    assert "'{{ role }}', false)" in macro and "enabled = false" in macro


def test_erp_base_has_five_related_tables_and_leaves_views_to_dbt():
    """The base creates the five ap tables with their four foreign keys and sets QUOTED_IDENTIFIER; views are dbt's."""
    sql = (SQL / "01_crear_base_y_datos.sql").read_text(encoding="utf-8")
    assert re.findall(r"CREATE TABLE ap\.(\w+)", sql) == ["proveedores", "cuentas_bancarias", "facturas", "movimientos_bancarios", "pagos"]
    assert len(re.findall(r"REFERENCES ap\.\w+", sql)) == 4
    assert "CREATE VIEW" not in sql and sql.index("SET QUOTED_IDENTIFIER ON") < sql.index("CREATE TABLE")


def test_macro_creates_the_procedures_and_reconciles_from_the_dbt_cross():
    """crear_procedimientos_erp generates the seven ap.usp_* procedures; usp_conciliar reads the dbt cross model."""
    macro = (MACROS / "crear_procedimientos_erp.sql").read_text(encoding="utf-8")
    procedures = re.findall(r"CREATE OR ALTER PROCEDURE {{ procedures }}\.(\w+)", macro)
    assert sorted(procedures) == sorted(["usp_registrar_proveedor", "usp_registrar_factura", "usp_registrar_facturas_lote",
                                         "usp_registrar_movimiento", "usp_registrar_pago", "usp_anular_factura", "usp_conciliar"])
    assert "adapter.quote(source('erp', 'proveedores').schema)" in macro
    for name in ("int_cruce_conciliacion", "rpt_conciliacion", "rpt_resumen_conciliacion"):
        assert "ref('" + name + "')" in macro


def test_report_values_are_english_unless_spanish_is_asked_for():
    """Readable values go through rpt_text (English default, var report_language: es); filters use the stable resultado_codigo."""
    project = (DBT / "dbt_project.yml").read_text(encoding="utf-8")
    assert "report_language: en" in project
    assert "-Language" in (DBT / "run_dbt.ps1").read_text(encoding="utf-8")
    report = (MODELS / "erp" / "marts" / "rpt_conciliacion.sql").read_text(encoding="utf-8")
    for code in ("MATCHED", "REVIEW_FUTURE_DATE", "OVERDUE", "PENDING", "UNIDENTIFIED", "BANK_CHARGE"):
        assert f"'{code}'" in report
    assert report.count("rpt_text(") >= 9 and "palabras_gasto_bancario" in report
    for path in MODELS.rglob("*.sql"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"resultado\s*(=|in)\s*\(?\s*'", text), f"{path.name} filters on the translated label"
        values = re.findall(r"then '([^']*[a-záéíóúñ]{3}[^']*)'", text, re.IGNORECASE)
        labels = [value for value in values if not re.fullmatch(r"[a-z]+(?:_[a-z]+)+", value)]
        assert not labels or "rpt_text" in text, f"{path.name} has an untranslated label"
    seed = (SEEDS / "criterios_cruce.csv").read_text(encoding="utf-8").splitlines()[0]
    assert seed == "puntaje,criterion,criterio,description,descripcion"


def test_future_dated_payments_are_never_applied_by_default():
    """The cross flags movements dated after today and usp_conciliar only applies them with @permitir_fechas_futuras = 1."""
    cross = (MODELS / "erp" / "intermediate" / "int_cruce_conciliacion.sql").read_text(encoding="utf-8")
    assert "fecha_futura" in cross and "getdate()" in cross
    macro = (MACROS / "crear_procedimientos_erp.sql").read_text(encoding="utf-8")
    assert "@permitir_fechas_futuras BIT = 0" in macro and "c.fecha_futura = 0 OR @permitir_fechas_futuras = 1" in macro
    payments = (MODELS / "erp" / "marts" / "rpt_movimientos_para_conciliar.sql").read_text(encoding="utf-8")
    assert re.search(r"^\s*tipo,?\s*$", payments, re.MULTILINE), "Autopilot must read the stated direction"


PRIMARY_KEYS = {
    "azure_mirror": {"latest_invoices": "extraction_id", "invoice_projection_status": "extraction_id"},
    "erp": {"stg_erp__proveedores": "proveedor_id", "stg_erp__cuentas_bancarias": "cuenta_id", "stg_erp__facturas": "factura_id",
            "stg_erp__movimientos": "movimiento_id", "stg_erp__pagos": "pago_id", "int_cruce_conciliacion": "factura_id",
            "rpt_conciliacion": "factura_id", "rpt_resumen_conciliacion": "resultado_codigo", "rpt_facturas_por_vencer": "factura_id",
            "rpt_facturas_para_conciliar": "factura_id", "rpt_movimientos_para_conciliar": "movimiento_id"},
    "neon": {"stg_flow__documentos": "documento_id", "stg_flow__extracciones": "extraccion_id", "stg_flow__mensajes": "mensaje_id",
             "stg_flow__lotes": "lote_id", "stg_flow__cruces": "cruce_id", "stg_flow__fuentes": "fuente_id",
             "stg_ignite__extracciones": "ignite_extraction_id", "rpt_flow_documentos": "documento_id",
             "rpt_azure_invoice_extractions": "extraction_id",
             "rpt_flow_cruce_erp": "cruce_id", "rpt_flow_lotes": "lote_id",
             "stg_flow__estadisticas": "estadistica_id", "rpt_flow_archivos": "documento_id",
             "rpt_flow_aprobaciones": "corrida_id", "rpt_flow_lotes_publicables": "run_id", "int_flow_calidad_extraccion": "document_id",
             "int_flow_factura_versiones": "documento_version_id", "int_flow_mirror_outcomes": "run_id",
             "rpt_flow_resumen_historico": "corrida_id", "rpt_flow_resumen_vigente": "estado"},
}
"""Primary key every model must expose and test (unique), so a duplicated row fails dbt build."""

COMPOSITE_KEYS = {"erp": {"rpt_antiguedad_saldos": "[ruc, moneda]"},
                  "azure_mirror": {"latest_invoice_items": "[extraction_id, item_number]"},
                  "neon": {"rpt_flow_estadisticas": "[dia, servicio, proveedor, modelo, paso]",
                           "rpt_flow_duplicados_confirmados": "[item_type, identity]",
                           "int_flow_publication_dependencies": "[run_id, prior_id]",
                           "rpt_flow_factura_detalle": "[documento_id, renglon]",
                           "rpt_azure_invoice_extraction_items": "[extraction_id, item_number]"}}
"""Models keyed by several columns (tested with unique_combination)."""

NATURAL_KEYS = {
    "facturas": "[proveedor_id, numero]",
    "movimientos_bancarios": "[cuenta_id, fecha, tipo, monto, clave_movimiento]",
    "pagos": "[factura_id, fecha_pago, monto, clave_pago]",
}
"""Business key of each ERP table, tested on the source with unique_combination."""


@pytest.mark.parametrize("folder", sorted(PRIMARY_KEYS))
def test_every_model_declares_and_selects_its_primary_key(folder):
    """Each model has a unique test on its primary key, and the key is one of its selected columns."""
    schema = (MODELS / folder / "schema.yml").read_text(encoding="utf-8")
    for model, key in PRIMARY_KEYS[folder].items():
        block = schema.split(f"- name: {model}\n", 1)[1].split("\n  - name: ", 1)[0]
        column = block.split(f"- name: {key}\n", 1)[1].split("\n      - name: ", 1)[0] if f"- name: {key}\n" in block else ""
        assert re.search(r"\[unique|- unique\b", column), f"{model}.{key} has no unique test"
        sql_text = next(MODELS.rglob(f"{model}.sql")).read_text(encoding="utf-8")
        assert re.search(rf"\b{key}\b", sql_text), f"{model} does not select {key}"
    for model, columns in COMPOSITE_KEYS[folder].items():
        block = schema.split(f"- name: {model}\n", 1)[1].split("\n  - name: ", 1)[0]
        assert "unique_combination" in block and f"columns: {columns}" in block, model
    models = {path.stem for path in MODELS.joinpath(folder).rglob("*.sql")}
    # The outcome view preserves duplicate JSON entries and has no exposed ordinal.
    unkeyed = {"neon": {"int_ejecutar_conciliacion"}, "azure_mirror": {"reconciliation_outcomes"}}
    assert models == set(PRIMARY_KEYS[folder]) | set(COMPOSITE_KEYS[folder]) | unkeyed.get(folder, set())


def test_erp_tables_have_natural_keys_in_the_database_and_in_dbt_tests():
    """The base script, the idempotent key macro and the source tests agree on each table's natural key."""
    base = (SQL / "01_crear_base_y_datos.sql").read_text(encoding="utf-8")
    keys = (MACROS / "crear_llaves_erp.sql").read_text(encoding="utf-8")
    sources = (MODELS / "erp" / "sources.yml").read_text(encoding="utf-8")
    assert "uq_proveedores_ruc UNIQUE" in base and "uq_cuentas_numero UNIQUE" in base and "UNIQUE (proveedor_id, numero)" in base
    for constraint in ("uq_movimientos_natural", "uq_pagos_natural"):
        assert constraint in base and constraint in keys
    for table, columns in NATURAL_KEYS.items():
        block = sources.split(f"- name: {table}\n", 1)[1].split("\n      - name: ", 1)[0]
        assert "unique_combination" in block and f"columns: {columns}" in block, table


def test_procedures_upsert_by_natural_key_under_lock():
    """Registering the same movement or payment twice keeps one row; an over-payment (a duplicate under another
    reference) is refused; the keys are created before the procedures and the tolerance is a dbt var."""
    macro = (MACROS / "crear_procedimientos_erp.sql").read_text(encoding="utf-8")
    assert "{% do crear_llaves_erp() %}" in macro and "var('tolerancia_monto')" in macro
    prefix = "CREATE OR ALTER PROCEDURE {{ procedures }}."
    for name in ("usp_registrar_factura", "usp_registrar_movimiento", "usp_registrar_pago"):
        body = macro.split(prefix + name, 1)[1].split("{% endset %}", 1)[0]
        assert "WITH (UPDLOCK, HOLDLOCK)" in body and "BEGIN TRANSACTION" in body, name
    pago = macro.split(prefix + "usp_registrar_pago", 1)[1].split("{% endset %}", 1)[0]
    assert "clave_pago = @clave" in pago and "THROW 50042" in pago and "0.01" not in pago
    assert "tolerancia_monto: 0.01" in (DBT / "dbt_project.yml").read_text(encoding="utf-8")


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
