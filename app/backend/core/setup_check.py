"""First-run setup on a new PC: Azure CLI, sign-in and Key Vault access for the model keys.

Model keys never live on the PC: `get_secret` reads them from Key Vault through the Azure CLI
and the user's session. A fresh install therefore needs the CLI and an `az login` with an
account that can read the vault. This module diagnoses what is missing and runs the two
fixes the window offers (install the CLI with winget, sign in), in a background thread.
"""

import os
import shutil
import subprocess
from typing import Any

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.settings import (
    ANTHROPIC_KEY_ENV,
    AZURE_OPENAI_KEY_ENV,
    DEEPSEEK_KEY_ENV,
    GEMINI_KEY_ENV,
    GROK_KEY_ENV,
    KIMI_KEY_ENV,
    MSFT_KEY_ENV,
    NO_WINDOW,
    PERPLEXITY_KEY_ENV,
    ZHIPU_KEY_ENV,
    az_path,
    get_secret,
    get_settings,
)

logger = get_logger("setup")

PROVIDER_SECRETS = {
    "anthropic": ANTHROPIC_KEY_ENV,
    "openai": AZURE_OPENAI_KEY_ENV,
    "gemini": GEMINI_KEY_ENV,
    "grok": GROK_KEY_ENV,
    "deepseek": DEEPSEEK_KEY_ENV,
    "kimi": KIMI_KEY_ENV,
    "msft": MSFT_KEY_ENV,
    "perplexity": PERPLEXITY_KEY_ENV,
    "zhipu": ZHIPU_KEY_ENV,
}
"""API key environment variable for each supported model provider."""

PROVIDER_NAMES = module_value("setup_check", "provider_names")
"""Provider names shown in the setup card."""

AZ_CHECK_TIMEOUT_SECONDS = module_value("setup_check", "az_check_timeout_seconds")
"""Timeout of one diagnostic `az` call."""

AZ_LOGIN_TIMEOUT_SECONDS = module_value("setup_check", "az_login_timeout_seconds")
"""How long the browser sign-in may take."""

CLI_INSTALL_TIMEOUT_SECONDS = module_value("setup_check", "cli_install_timeout_seconds")
"""How long the winget install of the Azure CLI may take."""

WINGET_AZURE_CLI = tuple(module_value("setup_check", "winget_azure_cli"))
"""winget arguments that install the Azure CLI (Windows asks for elevation)."""

AZURE_CLI_DOWNLOAD_URL = module_value("setup_check", "azure_cli_download_url")
"""Manual download of the Azure CLI installer, offered when winget is missing or fails."""

LOGIN_ENV = {"AZURE_CORE_LOGIN_EXPERIENCE_V2": "false", "AZURE_CORE_ONLY_SHOW_ERRORS": "true"}
"""Disable the interactive subscription picker: the windowless engine has no console to answer it."""


class SetupError(RuntimeError):
    """A setup step failed; the message is safe to show to the user."""


def provider_of(spec: str) -> str:
    """Return the provider of a `provider:model` id (bare ids are Claude)."""
    provider, _, model = (spec or "").partition(":")
    return provider if model else "anthropic"


def _az(args: list[str], timeout: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess | None:
    """Run the Azure CLI without a console window; None when it is missing, fails to start or times out."""
    az = az_path()
    if not az:
        return None
    try:
        return subprocess.run(
            [az, *args], capture_output=True, text=True, timeout=timeout, check=False,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env={**os.environ, **(env or {})},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("az %s failed: %s", args[0] if args else "", exc)
        return None


def signed_in_account() -> str:
    """Return the account of the current `az` session ('' when signed out or the CLI is missing)."""
    proc = _az(["account", "show", "--query", "user.name", "-o", "tsv"], AZ_CHECK_TIMEOUT_SECONDS)
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else ""


def vault_readable(vault: str) -> bool:
    """True when the signed-in account can list the vault's secrets (one id, never a value).

    `az.cmd` is a batch file: query expressions with parentheses break cmd's parsing, so none are used.
    """
    proc = _az(["keyvault", "secret", "list", "--vault-name", vault, "--maxresults", "1", "--query", "[].id", "-o", "tsv"], AZ_CHECK_TIMEOUT_SECONDS)
    return proc is not None and proc.returncode == 0


def check(full: bool = False) -> dict[str, Any]:
    """Diagnose the model keys; a ready PC answers fast unless `full` asks for the whole report."""
    settings = get_settings()
    default = provider_of(settings.model)
    if not full and get_secret(PROVIDER_SECRETS.get(default, "")):
        return {"ready": True}
    get_secret.cache_clear()
    az = az_path()
    account = signed_in_account() if az else ""
    providers = list(dict.fromkeys(provider_of(spec) for spec in settings.models))
    if account:
        ready = [p for p in providers if p in PROVIDER_SECRETS and get_secret(PROVIDER_SECRETS[p])]
    else:
        ready = [p for p in providers if p in PROVIDER_SECRETS and os.getenv(PROVIDER_SECRETS[p], "").strip()]
    report = {
        "ready": default in ready,
        "az_installed": bool(az),
        "account": account,
        "vault": settings.vault_name,
        "vault_ok": vault_readable(settings.vault_name) if account else False,
        "default_provider": PROVIDER_NAMES.get(default, default),
        "providers_ready": [PROVIDER_NAMES.get(p, p) for p in ready],
        "providers_missing": [PROVIDER_NAMES.get(p, p) for p in providers if p not in ready],
        "download_url": AZURE_CLI_DOWNLOAD_URL,
    }
    logger.info("Setup check: ready=%s az=%s signed_in=%s vault_ok=%s", report["ready"], report["az_installed"], bool(account), report["vault_ok"])
    return report


def az_login() -> None:
    """Sign in to Azure in the browser (tenant from settings).

    Raises:
        SetupError: the CLI is missing, the sign-in failed or timed out.
    """
    if not az_path():
        raise SetupError(tr("setup_install_first"))
    tenant = get_settings().azure_tenant
    proc = _az(["login", *(["--tenant", tenant] if tenant else [])], AZ_LOGIN_TIMEOUT_SECONDS, env=LOGIN_ENV)
    if proc is None:
        raise SetupError(tr("setup_login_timeout"))
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or [tr("setup_no_detail")]
        logger.warning("az login failed (exit %d)", proc.returncode)
        raise SetupError(tr("setup_login_failed", detail=detail[0][:200]))
    get_secret.cache_clear()
    logger.info("az login completed")


def install_azure_cli() -> None:
    """Install the Azure CLI with winget (Windows shows its elevation prompt).

    Raises:
        SetupError: winget is missing or the install did not leave `az` on the PC.
    """
    winget = shutil.which("winget")
    if not winget:
        raise SetupError(tr("setup_no_winget"))
    try:
        proc = subprocess.run(
            [winget, *WINGET_AZURE_CLI], capture_output=True, text=True, timeout=CLI_INSTALL_TIMEOUT_SECONDS,
            check=False, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("winget install of Azure CLI failed: %s", exc)
        raise SetupError(tr("setup_install_failed")) from exc
    if not az_path():
        logger.warning("winget exited %d and az is still missing", proc.returncode)
        raise SetupError(tr("setup_not_installed"))
    logger.info("Azure CLI installed")
