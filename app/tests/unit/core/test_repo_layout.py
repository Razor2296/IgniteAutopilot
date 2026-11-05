"""Repository hierarchy: the top-level folders and what never belongs in the repo (venvs, builds, caches, stray samples)."""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[4]
"""Repository root."""

TOP_LEVEL = {
    "app": "the product (backend, server, MCP servers, frontend, tests)",
    "dbt_objects": "reconciliation as code (ERP base, dbt models for SQL Server and Neon, procedures)",
    "packaging": "Windows installer (PyInstaller + Inno Setup)",
    "scripts": "secrets, cloud setup and CI helpers",
    ".github": "CI and deploy workflows",
    ".agents": "project skills",
}
"""Folders the repository is organized in, and what each one holds."""

NEVER_TRACKED = (".venv/", "__pycache__/", ".pytest_cache/", ".ruff_cache/", "release/", "build/", "dist/", ".env", "app/tests/unit/results/")
"""Local-only artifacts the root .gitignore must exclude (venvs live in %LOCALAPPDATA%, installers in the release)."""

TEST_LAYERS = {"core", "frontend", "integrations", "mcp_servers", "processors", "server", "tools", "voice", "dbt_objects"}
"""Unit-test folders, one per layer (same layout as Ignite Chat), plus dbt_objects."""


def test_top_level_folders_exist():
    """Each documented top-level folder is present."""
    for folder in TOP_LEVEL:
        assert (REPO / folder).is_dir(), folder


def test_legacy_sample_folder_is_gone():
    """The old samples/ folder was merged into dbt_objects/."""
    assert not (REPO / "samples").exists()


def test_local_artifacts_are_ignored():
    """Virtual environments, builds, installers, caches and test logs never reach git."""
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in NEVER_TRACKED:
        assert pattern in ignored, pattern


def test_unit_tests_mirror_the_layers():
    """app/tests/unit has one package per layer, each with tests."""
    unit = REPO / "app" / "tests" / "unit"
    layers = {p.name for p in unit.iterdir() if p.is_dir() and (p / "__init__.py").is_file()}
    assert layers == TEST_LAYERS
    for layer in layers:
        assert list((unit / layer).glob("test_*.py")), f"{layer} has no tests"
