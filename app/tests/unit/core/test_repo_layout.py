"""Repository hierarchy: the top-level folders, app/ without loose modules, and what never belongs in the repo
(venvs, builds, caches, stray samples)."""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[4]
"""Repository root."""

TOP_LEVEL = {
    "app": "the product: code, configuration, frontend, dbt project and tests",
    "packaging": "Windows installer (PyInstaller + Inno Setup)",
    "scripts": "secrets, cloud setup and CI helpers",
    ".github": "CI and deploy workflows",
    ".agents": "project skills",
    "docs": "architecture in Mermaid and the dbt data model in DBML (negocio / operacion)",
}
"""Folders the repository is organized in, and what each one holds."""

APP_FOLDERS = {
    "backend": "engine logic (core, processors, tools, integrations, voice)",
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

TEST_LAYERS = {"core", "frontend", "integrations", "mcp_servers", "processors", "server", "tools", "voice", "dbt_objects"}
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


def test_docs_cover_the_architecture_and_every_dbt_model():
    """docs/ holds the Mermaid architecture and one DBML per side (negocio = ERP, operacion = Neon flow); every dbt model,
    seed and declared source table appears in one of them, so a new model without documentation fails here."""
    docs = REPO / "docs"
    architecture = (docs / "architecture.md").read_text(encoding="utf-8")
    assert architecture.count("```mermaid") >= 5
    dbml = (docs / "dbt" / "negocio.dbml").read_text(encoding="utf-8") + (docs / "dbt" / "operacion.dbml").read_text(encoding="utf-8")
    dbt = REPO / "app" / "dbt_objects"
    names = [p.stem for folder in ("models", "seeds") for p in (dbt / folder).rglob("*") if p.suffix in (".sql", ".csv")]
    for sources in (dbt / "models").rglob("sources.yml"):
        names += [line.split("- name:")[1].strip() for line in sources.read_text(encoding="utf-8").splitlines()
                  if line.startswith("      - name:")]
    missing = [name for name in names if f".{name} {{" not in dbml]
    assert not missing, f"document these dbt objects in docs/dbt/*.dbml: {missing}"


def test_legacy_sample_folder_is_gone():
    """The old samples/ folder was merged into app/dbt_objects/."""
    assert not (REPO / "samples").exists()


def test_local_artifacts_are_ignored():
    """Virtual environments, builds, installers, caches and test logs never reach git."""
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in NEVER_TRACKED:
        assert pattern in ignored, pattern


def test_container_image_skips_desktop_and_dbt():
    """The Linux image needs neither the Windows window nor the dbt project."""
    ignored = (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "app/desktop" in ignored and "app/dbt_objects" in ignored


def test_unit_tests_mirror_the_layers():
    """app/tests/unit has one package per layer, each with tests."""
    unit = REPO / "app" / "tests" / "unit"
    layers = {p.name for p in unit.iterdir() if p.is_dir() and (p / "__init__.py").is_file()}
    assert layers == TEST_LAYERS
    for layer in layers:
        assert list((unit / layer).glob("test_*.py")), f"{layer} has no tests"
