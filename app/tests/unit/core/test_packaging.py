"""Installer and CI quota rules (same mechanism as Ignite Chat), checked statically."""

import json
import logging
import re
import runpy
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

REPO_DIR = Path(__file__).resolve().parents[4]
"""Repository root."""

BUILD_SCRIPT = (REPO_DIR / "packaging" / "build_installer.ps1").read_text(encoding="utf-8")
"""PyInstaller + Inno Setup build script."""

INSTALLER = (REPO_DIR / "packaging" / "IgniteAutopilot.iss").read_text(encoding="utf-8")
"""Inno Setup script."""

WORKFLOWS = REPO_DIR / ".github" / "workflows"
"""GitHub Actions workflows."""


def test_build_bundles_every_registry_module():
    """Every module the MCP registry starts lives in a package the build collects, plus config and frontend data."""
    for package in ("backend", "server", "mcp_servers"):
        assert f"'--collect-submodules', '{package}'" in BUILD_SCRIPT
    assert "'--hidden-import', 'desktop.launcher'" in BUILD_SCRIPT and "'--hidden-import', 'win32timezone'" in BUILD_SCRIPT
    assert "config');config" in BUILD_SCRIPT and "frontend');frontend" in BUILD_SCRIPT
    assert (REPO_DIR / "app" / "desktop" / "icon.ico").is_file() and "desktop\\icon.ico" in BUILD_SCRIPT
    registry = json.loads((REPO_DIR / "app" / "config" / "mcp_servers.json").read_text(encoding="utf-8"))
    for spec in registry["servers"].values():
        if spec.get("command") == "{python}":
            assert spec["args"][0] == "-m" and spec["args"][1].startswith("mcp_servers."), spec["args"]


def test_build_sees_app_packages_and_verifies_them():
    """collect-submodules runs in a child process that ignores --paths: PYTHONPATH must point at app/, and the
    build fails if server.main or an MCP server is missing (regression: the first exe died with 'No module named server')."""
    assert "$env:PYTHONPATH = $app" in BUILD_SCRIPT and "PYZ-00.toc" in BUILD_SCRIPT
    for module in ("server.main", "mcp_servers.core.workspace_server", "desktop.launcher"):
        assert f"'{module}'" in BUILD_SCRIPT


def test_build_is_windowless_and_outside_onedrive():
    """One windowless exe, built in %TEMP% (OneDrive locks and pythonnet both break builds inside it)."""
    assert "'--noconsole'" in BUILD_SCRIPT and "$env:TEMP" in BUILD_SCRIPT and "desktop\\autopilot.py" in BUILD_SCRIPT


def test_upgrade_replaces_only_the_bundled_dbt_models():
    """Moved SQL files must not survive in the old staging directories."""
    cleanup = INSTALLER.split("[InstallDelete]")[1].split("[Files]")[0].strip()
    assert cleanup == r'Type: filesandordirs; Name: "{app}\_internal\dbt_objects\models"'
    assert 'Source: "{#SourceDir}\\*"; DestDir: "{app}"; Flags: recursesubdirs' in INSTALLER


def test_installer_creates_the_existing_dbt_venv_when_it_is_missing():
    """The installer checks existing dbt environments as well as new installations."""
    script = (REPO_DIR / "packaging" / "Install-DbtVenv.ps1").read_text(encoding="utf-8")
    readme = (REPO_DIR / "app" / "dbt_objects" / "README.md").read_text(encoding="utf-8")
    assert "Install-DbtVenv.ps1" in INSTALLER and "dontcopy" in INSTALLER and "ExtractTemporaryFile('Install-DbtVenv.ps1')" in INSTALLER
    assert "IgniteAutopilot\\dbt-venv" in script and "Test-Path $Dbt" in script and "exit 0" in script
    assert "Programs\\Python\\Python311\\python.exe" in script
    assert "pip check" in script and "pyodbc.drivers()" in script
    for package in ("dbt-core>=1.12,<1.13", "dbt-sqlserver>=1.12,<1.13", "dbt-postgres>=1.11", "pyodbc>=5.1"):
        assert package in script and package in readme


def test_installer_is_per_user_with_engine_autostart():
    """No admin rights, data kept across reinstalls, optional Windows autostart of the engine, engine stopped before upgrades."""
    assert "PrivilegesRequired=lowest" in INSTALLER and r"{localappdata}\Programs" in INSTALLER
    assert re.search(r'CurrentVersion\\Run".*--engine".*Tasks: autostart', INSTALLER)
    assert "PrepareToInstall" in INSTALLER and "taskkill" in INSTALLER and ".env" in INSTALLER


def test_installer_workflow_saves_actions_quota():
    """PR + manual only, newer commits cancel older builds, the installer goes to a rolling release (never an artifact)."""
    text = (WORKFLOWS / "build-windows-installer.yml").read_text(encoding="utf-8")
    assert "pull_request:" in text and "workflow_dispatch:" in text and "push:" not in text
    assert "cancel-in-progress: true" in text and "installer-latest" in text and "--clobber" in text
    assert "upload-artifact" not in text


@pytest.mark.parametrize(("name", "cancel"), [("ci.yml", "true"), ("deploy-aca.yml", "false"), ("deploy-cloudrun.yml", "false")])
def test_workflows_have_concurrency(name, cancel):
    """Checks cancel superseded runs; deploys queue instead of being cut halfway."""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert "concurrency:" in text and f"cancel-in-progress: {cancel}" in text


def test_no_workflow_uploads_artifacts():
    """No workflow stores artifacts (500 MB quota on GitHub Free private repos)."""
    offenders = [p.name for p in WORKFLOWS.glob("*.yml") if "upload-artifact" in p.read_text(encoding="utf-8")]
    logger.info("Workflows checked for artifacts: %s", offenders or "none")
    assert not offenders


def test_apim_probe_stops_on_connection_failure(monkeypatch):
    """An unreachable gateway must not trigger another request or a local fallback."""
    script = runpy.run_path(str(REPO_DIR / "scripts/check_apim_mcp.py"))
    calls = []

    def unavailable(headers, method, params, sequence):
        """Reject the first protocol message without a real connection."""
        calls.append(method)
        raise ConnectionError("APIM unavailable")

    monkeypatch.setitem(script["probe"].__globals__, "rpc", unavailable)
    with pytest.raises(ConnectionError, match="APIM unavailable"):
        script["probe"]({})
    assert calls == ["initialize"]


def test_apim_check_requires_ready_main(monkeypatch):
    """A stale or still-starting revision is not a valid integration test target."""
    script = runpy.run_path(str(REPO_DIR / "scripts/check_apim_mcp.py"))
    settings = script["deployment"]()
    revision = {"ready": "a", "latest": "b", "mode": "Single", "image": "stale"}
    check = script["verify_revision"]
    monkeypatch.setattr(script["subprocess"], "check_output", lambda *a, **kw: "current refs/heads/main")
    monkeypatch.setitem(check.__globals__, "azure", lambda *a: json.dumps(revision))
    for ready in ("a", "b"):
        revision["ready"] = ready
        with pytest.raises(RuntimeError, match="current main"):
            check(settings)
    revision["image"] = settings["ACR_LOGIN_SERVER"] + "/" + settings["IMAGE_NAME"] + ":current"
    assert check(settings) == "current"


@pytest.mark.parametrize("name", ["deploy-aca.yml", "deploy-cloudrun.yml"])
def test_deploys_only_follow_container_inputs(name):
    """Keep manual releases available and skip Function, docs and desktop-only pushes."""
    workflow = (WORKFLOWS / name).read_text(encoding="utf-8")
    push, manual, _ = workflow.partition("  workflow_dispatch:")
    assert manual and "branches: [main]" in push
    paths = re.findall(r'^      - "([^"]+)"$', push, re.MULTILINE)
    assert paths[:4] == ["app/**", "!app/tests/**", "!app/frontend/**", "!app/desktop/**"]
    assert {"Dockerfile", "requirements-server.txt", ".dockerignore", f".github/workflows/{name}"} <= set(paths)
    assert all(path.startswith(("scripts/ci/", ".github/workflows/")) for path in paths[7:])


def test_apim_check_accepts_only_latest_release_after_skipped_push(monkeypatch):
    """A docs-only merge may keep the latest published SHA, never an older image."""
    script = runpy.run_path(str(REPO_DIR / "scripts/check_apim_mcp.py"))
    check = script["verify_revision"]
    settings = script["deployment"]()
    prefix = settings["ACR_LOGIN_SERVER"] + "/" + settings["IMAGE_NAME"] + ":"
    revision = {"ready": "a", "latest": "a", "mode": "Single", "image": prefix + "a" * 40}

    def git(args, **kwargs):
        """Return a remote main head and its most recent deployable first-parent change."""
        if args[1] == "ls-remote":
            return "b" * 40 + " refs/heads/main"
        if args[1] == "fetch":
            return b""
        if args[1] == "show":
            return (WORKFLOWS / "deploy-aca.yml").read_text(encoding="utf-8")
        assert args[1] == "log" and "--first-parent" in args
        assert ":(exclude,glob)app/tests/**" in args and ":(glob)app/**" in args
        return "a" * 40

    monkeypatch.setattr(script["subprocess"], "check_output", git)
    monkeypatch.setitem(check.__globals__, "azure", lambda *a: json.dumps(revision))
    assert check(settings) == "a" * 40
    revision["image"] = prefix + "c" * 40
    with pytest.raises(RuntimeError, match="current main"):
        check(settings)
