"""Repository hierarchy: the top-level folders, app/ without loose modules, and what never belongs in the repo
(venvs, builds, caches, stray samples)."""

import importlib.util
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[4]
"""Repository root."""

TOP_LEVEL = {
    "app": "the product: code, configuration, frontend, dbt project and tests",
    "packaging": "Windows installer (PyInstaller + Inno Setup)",
    "scripts": "secrets, cloud setup and CI helpers",
    "functions": "independently deployed Azure Functions projects",
    ".github": "CI and deploy workflows",
    ".agents": "project skills",
    "docs": "architecture in Mermaid and the dbt data model in DBML (negocio / operacion)",
}
"""Folders the repository is organized in, and what each one holds."""

APP_FOLDERS = {
    "backend": "engine logic (core, processors, tools, integrations, processes)",
    "server": "FastAPI engine",
    "mcp_servers": "every MCP server",
    "desktop": "the window (launcher) and the installed exe's entry point (autopilot) with its icon",
    "frontend": "the window's HTML/CSS/JS",
    "config": "autopilot.env, modules.json, text resources (prompts, sql, templates, reports, i18n) and the MCP registries",
    "dbt_objects": "reconciliation as code (ERP base, dbt models for SQL Server and Neon, procedures)",
    "tests": "unit tests, one package per layer",
}
"""Everything app/ holds: folders only, no loose modules or files."""

NEVER_TRACKED = (".venv/", "__pycache__/", ".pytest_cache/", ".ruff_cache/", "release/", "build/", "dist/", ".env", "app/tests/unit/results/")
"""Local-only artifacts the root .gitignore must exclude (venvs live in %LOCALAPPDATA%, installers in the release)."""

TEST_LAYERS = {"core", "frontend", "integrations", "mcp_servers", "processors", "server", "tools", "processes", "dbt_objects"}
"""Unit-test folders, one per layer (same layout as Ignite Chat), plus dbt_objects."""


def test_top_level_folders_exist():
    """Each documented top-level folder is present; dbt_objects lives inside app/ now."""
    for folder in TOP_LEVEL:
        assert (REPO / folder).is_dir(), folder
    assert not (REPO / "dbt_objects").exists()


def test_app_has_only_its_folders():
    """app/ is grouped in folders: no loose modules (the window and the exe entry live in app/desktop)."""
    entries = {p.name for p in (REPO / "app").iterdir() if p.name != "__pycache__"}
    assert entries == set(APP_FOLDERS)
    for name in ("launcher.py", "autopilot.py", "icon.ico", "__init__.py"):
        assert (REPO / "app" / "desktop" / name).is_file(), name


DBT = REPO / "app" / "dbt_objects"
"""The dbt project."""

NEGOCIO_LAYERS = ("01_fuentes", "02_staging", "03_intermedio", "04_reportes")
"""DBML file per layer of every business case (plus 00_caso_completo)."""

_GENERATOR_SPEC = importlib.util.spec_from_file_location("generate_negocio_layers", REPO / "scripts" / "docs" / "generate_negocio_layers.py")
LAYER_GENERATOR = importlib.util.module_from_spec(_GENERATOR_SPEC)
"""The script that writes each case's layer files from its complete model."""
_GENERATOR_SPEC.loader.exec_module(LAYER_GENERATOR)


def dbt_objects(folder: Path, seeds: Path | None = None) -> list[str]:
    """Names of the models under `folder`, the tables its sources.yml declares and the seeds in `seeds`."""
    names = [p.stem for p in folder.rglob("*.sql")] + ([p.stem for p in seeds.glob("*.csv")] if seeds else [])
    for sources in folder.rglob("sources.yml"):
        names += [line.split("- name:")[1].strip() for line in sources.read_text(encoding="utf-8").splitlines()
                  if line.startswith("      - name:")]
    return names


def dbml_tables(path: Path, own_only: bool = False) -> set[str]:
    """Table names (without schema) declared in a DBML file; `own_only` leaves out the grey tables of other layers."""
    return {line.split()[1].split(".")[-1] for line in path.read_text(encoding="utf-8").splitlines()
            if line.startswith("Table ") and not (own_only and LAYER_GENERATOR.NEIGHBOR_COLOR in line)}


def test_docs_cover_the_architecture():
    """Shared and payment architecture guides retain their diagrams and common legend."""
    architecture = (REPO / "docs" / "shared" / "architecture.md").read_text(encoding="utf-8")
    payments = (REPO / "docs/use_cases/conciliacion_pagos/payment-architecture.md").read_text(encoding="utf-8")
    assert architecture.count("```mermaid") >= 6 and "classDef" in architecture and "Color legend" in architecture
    assert payments.count("```mermaid") >= 2 and "stateDiagram-v2" in payments


def test_every_business_case_is_documented_by_layer():
    """Owner rule (2026-11-12): docs/dbt/negocio/<caso>/ has the complete model and one DBML per layer; every model, seed
    and source of the case's ERP side is in the complete model and in exactly one layer."""
    for case in (p for p in (DBT / "models").iterdir() if p.is_dir()):
        folder = REPO / "docs" / "dbt" / "negocio" / case.name
        assert (folder / "README.md").is_file(), f"docs/dbt/negocio/{case.name}/README.md"
        complete = dbml_tables(folder / "00_caso_completo.dbml")
        layers = {layer: dbml_tables(folder / f"{layer}.dbml", own_only=True) for layer in NEGOCIO_LAYERS}
        for name in dbt_objects(case / "erp", DBT / "seeds" / case.name):
            assert name in complete, f"{case.name}: {name} missing in 00_caso_completo.dbml"
            assert sum(name in tables for tables in layers.values()) == 1, f"{case.name}: {name} must be in exactly one layer"


def ref_tables(line: str) -> list[str]:
    """The two tables of a DBML `Ref:` line (single column `s.t.c` or composite `s.t.(a, b)`)."""
    body = line.split(":", 1)[1].split(" [", 1)[0]
    sides = re.split(r" (?:<>|<|>|-) ", body.strip())
    return [side.split(".(", 1)[0] if ".(" in side else side.rsplit(".", 1)[0] for side in sides]


def test_no_loose_entities_in_the_data_model():
    """Owner rule (2026-11-12, "no dejes cabos sueltos"): every table of every DBML under docs/dbt takes part in at least
    one relationship."""
    for path in (REPO / "docs" / "dbt").rglob("*.dbml"):
        lines = path.read_text(encoding="utf-8").splitlines()
        tables = {line.split()[1] for line in lines if line.startswith("Table ")}
        related = {table for line in lines if line.startswith("Ref:") for table in ref_tables(line)}
        loose = sorted(tables - related)
        assert not loose, f"{path.relative_to(REPO)}: tables without any relationship: {loose}"


def test_layer_files_are_generated_from_the_complete_model():
    """The per-layer DBML files of each case are exactly what scripts/docs/generate_negocio_layers.py writes from
    00_caso_completo.dbml (edit the complete model, then run the script)."""
    for case in (p for p in (REPO / "docs" / "dbt" / "negocio").iterdir() if p.is_dir()):
        for name, content in LAYER_GENERATOR.generate(case.name).items():
            assert (case / name).read_text(encoding="utf-8") == content, f"run scripts/docs/generate_negocio_layers.py {case.name} ({name})"


def test_operations_side_is_documented():
    """docs/dbt/operacion.dbml (shared by every case) holds every Neon model and declared source."""
    tables = dbml_tables(REPO / "docs" / "dbt" / "operacion.dbml")
    execution_objects = {"int_ejecutar_conciliacion", "reconciliation_requests"}
    operations = (REPO / "docs" / "dbt" / "operacion.dbml").read_text(encoding="utf-8")
    assert all(name in operations for name in execution_objects)
    missing = [name for case in (DBT / "models").iterdir() if case.is_dir()
               for name in dbt_objects(case / "neon") if name not in tables and name not in execution_objects]
    assert not missing, f"document these dbt objects in docs/dbt/operacion.dbml: {missing}"


def test_legacy_sample_folder_is_gone():
    """The old samples/ folder was merged into app/dbt_objects/."""
    assert not (REPO / "samples").exists()


def test_local_artifacts_are_ignored():
    """Virtual environments, builds, installers, caches and test logs never reach git."""
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in NEVER_TRACKED:
        assert pattern in ignored, pattern


def test_container_image_includes_dbt_runtime_without_desktop_or_build_artifacts():
    """The cloud can run the reconciliation dbt project without desktop files or local dbt artifacts."""
    ignored = (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "app/desktop" in ignored and "app/dbt_objects" not in ignored
    assert {"app/dbt_objects/target", "app/dbt_objects/logs"}.issubset(ignored)
    assert "dbt-postgres" in dockerfile and "/opt/dbt/bin/dbt /usr/local/bin/dbt" in dockerfile
    dbt_packages = dockerfile.split("/opt/dbt/bin/pip install", 1)[1].splitlines()[0]
    assert "pyodbc>=5.1" in dbt_packages
    assert '/opt/dbt/bin/python -c "import pyodbc' in dockerfile.split("USER autopilot", 1)[1]


def test_unit_tests_mirror_the_layers():
    """app/tests/unit has one package per layer, each with tests."""
    unit = REPO / "app" / "tests" / "unit"
    layers = {p.name for p in unit.iterdir() if p.is_dir() and (p / "__init__.py").is_file()}
    assert layers == TEST_LAYERS
    for layer in layers:
        assert list((unit / layer).glob("test_*.py")), f"{layer} has no tests"


def test_repo_does_not_override_azure_sql_free_tier_or_auto_pause():
    """POC reporting Azure SQL stays on the free serverless offer with auto-pause; IaC must not force SKU or pause."""
    forbidden = ("autoPauseDelay", "auto_pause_delay", "GP_S_Gen5", "sqlcopt", "Serverless")
    roots = [REPO / "scripts", REPO / "functions", REPO / ".github"]
    offenders = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.suffix.lower() not in {".bicep", ".json", ".yml", ".yaml", ".sh", ".ps1", ".md"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            hits = [token for token in forbidden if token in text]
            if hits:
                offenders.append(f"{path.relative_to(REPO)}:{','.join(hits)}")
    assert offenders == [], "Azure SQL free-tier/auto-pause must stay portal-managed; remove: " + "; ".join(offenders)
