"""First-run setup: diagnosis of the model keys, az login / Azure CLI install, engine routes and restart (no real az)."""

import logging
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.core import settings, setup_check
from backend.processes.conciliacion_pagos.settings import payment_settings
from backend.processors import brains
from backend.processors.runs import RunStore, ThreadStore
from desktop import launcher
from server import main as server

logger = logging.getLogger(__name__)

TOKEN = "t" * 43
"""Engine token used by the route tests."""


def test_neon_extraction_polling_is_opt_in(monkeypatch):
    """Leave the payment scheduler enabled independently of desktop extraction notices."""
    assert not settings.get_settings().ignite_watch_enabled
    assert settings.get_settings().mcp_watches_enabled
    monkeypatch.setenv("AUTOPILOT_IGNITE_WATCH_ENABLED", "true")
    settings.get_settings.cache_clear()
    assert settings.get_settings().ignite_watch_enabled


def test_provider_configuration_consistency():
    """Every selectable provider has matching setup, runtime and vault configuration."""
    assert set(brains.PROVIDERS) == set(setup_check.PROVIDER_NAMES) == set(setup_check.PROVIDER_SECRETS)
    assert set(brains.PROVIDERS) == {"anthropic", "openai", "gemini", *brains.COMPATIBLE_PROVIDERS}
    for provider, key in setup_check.PROVIDER_SECRETS.items():
        assert settings.SECRET_ENV_TO_VAULT[key] == key.replace("_", "-")
        if provider in brains.COMPATIBLE_PROVIDERS:
            assert brains.COMPATIBLE_PROVIDERS[provider][2] == key


def completed(args: list[str], code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    """Build a finished process result."""
    return subprocess.CompletedProcess(args, code, out, err)


@pytest.fixture
def fake_az(monkeypatch):
    """Pretend the Azure CLI is installed; record every call and answer from a table keyed by the first two args."""
    calls: list[tuple[list[str], dict]] = []
    answers: dict[tuple[str, ...], subprocess.CompletedProcess] = {}

    def run(args, timeout, env=None):
        """Record the call and return the scripted answer (signed out by default)."""
        calls.append((args, env or {}))
        return answers.get(tuple(args[:2]), completed(args, 1, err="Please run 'az login'"))

    monkeypatch.setattr(setup_check, "az_path", lambda: "C:/az.cmd")
    monkeypatch.setattr(setup_check, "_az", run)
    return calls, answers


def test_reviewer_env_without_azure(tmp_path, monkeypatch):
    """The documented user profile loads a personal model key without Azure or scheduled reconciliation."""
    example = (Path(__file__).resolve().parents[4] / ".env.example").read_text(encoding="utf-8")
    assert "GEMINI_API_KEY=\n" in example
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("AUTOPILOT_DISABLE_VAULT", raising=False)
    monkeypatch.setattr(settings, "az_path", lambda: pytest.fail("Unexpected vault access"))
    monkeypatch.setattr(setup_check, "az_path", lambda: pytest.fail("Unexpected Azure sign-in"))
    (tmp_path / ".env").write_text(example.replace("GEMINI_API_KEY=\n", "GEMINI_API_KEY=g-test\n"), encoding="utf-8")
    config = settings.get_settings()
    assert config.models == [config.model] and config.model.startswith("gemini:")
    assert config.runtime_mode == "local" and not config.fallback_model
    assert not payment_settings().reconcile_times and not config.notify_activity and not config.rag_enabled
    assert not config.profile.email and not config.smtp_user
    assert settings.get_secret("GEMINI_API_KEY") == "g-test"
    assert setup_check.check() == {"ready": True}
    assert not settings.get_secret("UNCONFIGURED_REVIEW_SECRET")


def test_ready_pc_answers_fast_without_az(monkeypatch):
    """With the default provider's key available, the quick check never shells out."""
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    monkeypatch.setattr(setup_check, "_az", lambda *a, **k: pytest.fail("az must not run on the fast path"))
    assert setup_check.check() == {"ready": True}


def test_missing_cli_is_reported(monkeypatch):
    """No Azure CLI: not ready, nothing signed in, every provider missing, download link offered."""
    monkeypatch.setattr(setup_check, "az_path", lambda: "")
    report = setup_check.check(full=True)
    assert report["ready"] is False and report["az_installed"] is False and report["account"] == ""
    assert "Gemini" in report["providers_missing"] and report["download_url"].startswith("https://")


def test_signed_out_and_denied_vault(fake_az, monkeypatch):
    """Signed out: account empty, vault not checked. Signed in without access: vault_ok False."""
    calls, answers = fake_az
    report = setup_check.check(full=True)
    assert report["az_installed"] is True and report["account"] == "" and report["vault_ok"] is False
    assert not any(args[:2] == ["keyvault", "secret"] for args, _ in calls)
    answers[("account", "show")] = completed([], 0, "julian@example.edu\n")
    report = setup_check.check(full=True)
    assert report["account"] == "julian@example.edu" and report["vault_ok"] is False and report["ready"] is False


def test_signed_in_with_vault_access_is_ready(fake_az, monkeypatch):
    """Signed in, vault readable and the default key resolved: ready, with the providers that have keys."""
    _, answers = fake_az
    answers[("account", "show")] = completed([], 0, "julian@example.edu")
    answers[("keyvault", "secret")] = completed([], 0, "14")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    report = setup_check.check(full=True)
    assert report["ready"] is True and report["vault_ok"] is True
    assert "Claude" not in report["providers_ready"] and "Gemini" in report["providers_ready"]


def test_az_arguments_survive_the_batch_wrapper(fake_az):
    """az.cmd is a batch file: no argument may contain parentheses (cmd breaks on them)."""
    calls, answers = fake_az
    answers[("account", "show")] = completed([], 0, "julian@example.edu")
    setup_check.check(full=True)
    assert calls and all("(" not in arg and ")" not in arg for args, _ in calls for arg in args)


def test_az_login_uses_tenant_and_no_interactive_picker(fake_az, monkeypatch):
    """`az login` targets the configured tenant with the subscription picker off; failures carry the last error line."""
    calls, answers = fake_az
    monkeypatch.setenv("AUTOPILOT_AZURE_TENANT", "tenant-123")
    settings.get_settings.cache_clear()
    with pytest.raises(setup_check.SetupError, match="No se pudo iniciar sesión: Please run"):
        setup_check.az_login()
    args, env = calls[-1]
    assert args == ["login", "--tenant", "tenant-123"] and env["AZURE_CORE_LOGIN_EXPERIENCE_V2"] == "false"
    answers[("login", "--tenant")] = completed([], 0, "[]")
    setup_check.az_login()


def test_az_login_without_cli(monkeypatch):
    """Signing in before installing the CLI explains the order."""
    monkeypatch.setattr(setup_check, "az_path", lambda: "")
    with pytest.raises(setup_check.SetupError, match="instala Azure CLI"):
        setup_check.az_login()


def test_install_cli_with_winget(monkeypatch):
    """No winget: clear error. winget runs but az is still missing: error. az appears: success."""
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: None)
    with pytest.raises(setup_check.SetupError, match="winget no está disponible"):
        setup_check.install_azure_cli()
    seen = []
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: "C:/winget.exe")
    monkeypatch.setattr(setup_check.subprocess, "run", lambda args, **kw: seen.append(args) or completed(args, 0))
    monkeypatch.setattr(setup_check, "az_path", lambda: "")
    with pytest.raises(setup_check.SetupError, match="no quedó instalado"):
        setup_check.install_azure_cli()
    assert seen[0][:5] == ["C:/winget.exe", "install", "-e", "--id", "Microsoft.AzureCLI"]
    monkeypatch.setattr(setup_check, "az_path", lambda: "C:/az.cmd")
    setup_check.install_azure_cli()


def test_az_path_finds_a_fresh_install_off_path(tmp_path, monkeypatch):
    """An Azure CLI installed after the engine started (stale PATH) is still found in its install folder."""
    az = tmp_path / "az.cmd"
    az.write_text("@echo off", encoding="utf-8")
    monkeypatch.setattr(settings.shutil, "which", lambda name: None)
    monkeypatch.setattr(settings, "AZ_INSTALL_PATHS", (str(tmp_path / "missing.cmd"), str(az)))
    assert settings.az_path() == str(az)
    monkeypatch.setattr(settings, "AZ_INSTALL_PATHS", ())
    assert settings.az_path() == ""


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with the real routes but no lifespan (no MCP servers, no watchers)."""

    @asynccontextmanager
    async def no_lifespan(_app):
        """Skip engine startup."""
        yield

    monkeypatch.setattr(server.app.router, "lifespan_context", no_lifespan)
    monkeypatch.setattr(server.engine, "token", TOKEN)
    monkeypatch.setattr(server.engine, "runs", RunStore(), raising=False)
    monkeypatch.setattr(server.engine, "threads", ThreadStore(tmp_path / "threads"), raising=False)
    monkeypatch.setattr(server.engine, "setup_job", {"job": "", "error": ""}, raising=False)
    with TestClient(server.app) as test_client:
        yield test_client


def test_setup_routes_report_jobs_and_errors(client, monkeypatch):
    """GET /api/setup merges the report and the job; a failed login job leaves a readable error."""
    headers = {"X-Autopilot-Token": TOKEN}
    monkeypatch.setattr(server, "setup_check", lambda full: {"ready": False, "full": full})

    def failing_login() -> None:
        """Simulate a cancelled browser sign-in."""
        raise setup_check.SetupError("No se pudo iniciar sesión: cancelado")

    monkeypatch.setattr(server, "az_login", failing_login)
    assert client.get("/api/setup?full=true", headers=headers).json() == {"ready": False, "full": True, "job": "", "job_error": ""}
    assert client.post("/api/setup/login", headers=headers).json() == {"ok": True}
    for _ in range(50):
        report = client.get("/api/setup", headers=headers).json()
        if report["job_error"]:
            break
        time.sleep(0.05)
    assert report["job"] == "" and "cancelado" in report["job_error"]
    assert client.post("/api/setup/login").status_code == 401


def test_restart_route_needs_the_uvicorn_server(client, monkeypatch):
    """Without the uvicorn server (tests, cloud wrappers) restart is refused; with it, should_exit is set."""
    headers = {"X-Autopilot-Token": TOKEN}
    monkeypatch.setattr(server.engine, "server", None, raising=False)
    assert client.post("/api/setup/restart", headers=headers).status_code == 409

    class FakeServer:
        """Stand-in for uvicorn.Server."""

        should_exit = False

    fake = FakeServer()
    monkeypatch.setattr(server.engine, "server", fake, raising=False)
    assert client.post("/api/setup/restart", headers=headers).json() == {"ok": True}
    for _ in range(40):
        if fake.should_exit:
            break
        time.sleep(0.05)
    assert fake.should_exit is True


def test_bridge_restart_waits_for_the_old_engine(monkeypatch):
    """The bridge asks for a restart, waits until the old engine stops answering, then starts a new one."""
    alive = iter([True, True, False])
    started = []
    bridge = launcher.DesktopBridge()
    monkeypatch.setattr(bridge, "_call", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(launcher, "engine_alive", lambda: next(alive, False))
    monkeypatch.setattr(launcher, "start_engine", lambda: started.append(True) or True)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: None)
    assert bridge.restart_engine() is True and started == [True]
    monkeypatch.setattr(bridge, "_call", lambda *a, **k: {"error": "Espera a que termine la tarea en curso."})
    assert bridge.restart_engine() is False and started == [True]


def test_setup_card_is_wired_in_the_window():
    """The card exists, runs at startup, restarts the engine when ready and writes details with textContent."""
    frontend = Path(__file__).resolve().parents[3] / "frontend"
    index = (frontend / "index.html").read_text(encoding="utf-8")
    app_js = (frontend / "js" / "app.js").read_text(encoding="utf-8")
    assert 'id="setup-overlay"' in index and 'id="setup-install"' in index and 'id="setup-login"' in index
    assert "checkSetup(false);" in app_js and "api('restart_engine')" in app_js
    step = app_js.split("function setStep(", 1)[1].split("\n    function ", 1)[0]
    assert ".textContent = detail" in step and "innerHTML" not in step
