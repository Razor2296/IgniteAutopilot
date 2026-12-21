"""Autopilot configuration: versioned defaults, user overrides and secret resolution.

Load order (first wins): process env, user `.env` (data dir, then repo root),
versioned `app/config/autopilot.env`. Secrets never live in the versioned file;
they come from env or from Azure Key Vault through the signed-in Azure CLI.
"""

import json
import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values, set_key
from pydantic import BaseModel, Field

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.paths import APP_DIR, CONFIG_DIR, data_dir

LANGUAGE_ENV = "AUTOPILOT_LANGUAGE"
"""Env var with the user's language; the installer's choice is written to the user `.env` under this name."""

DISABLE_VAULT_ENV = "AUTOPILOT_DISABLE_VAULT"
"""Env var that, set to 1, stops the Key Vault fallback (cloud images and tests use env secrets only)."""

MCP_REGISTRY_ENV = "AUTOPILOT_MCP_REGISTRY"
"""Env var with the versioned MCP registry file name (the cloud image uses mcp_servers.cloud.json)."""

ANTHROPIC_KEY_ENV = "ANTHROPIC_API_KEY"
"""Secret: Anthropic API key (Key Vault ANTHROPIC-API-KEY)."""

GEMINI_KEY_ENV = "GEMINI_API_KEY"
"""Secret: Gemini API key for embeddings, voice notes and documents (Key Vault GEMINI-API-KEY)."""

GROK_KEY_ENV = "GROK_API_KEY"
"""Secret: xAI Grok API key (Key Vault GROK-API-KEY)."""

DEEPSEEK_KEY_ENV = "DEEPSEEK_API_KEY"
"""Secret: DeepSeek API key (Key Vault DEEPSEEK-API-KEY)."""

KIMI_KEY_ENV = "KIMI_API_KEY"
"""Secret: Moonshot Kimi API key (Key Vault KIMI-API-KEY)."""

MSFT_KEY_ENV = "MSFT_API_KEY"
"""Secret: Microsoft Foundry MAI API key (Key Vault MSFT-API-KEY)."""

PERPLEXITY_KEY_ENV = "PERPLEXITY_API_KEY"
"""Secret: Perplexity API key (Key Vault PERPLEXITY-API-KEY)."""

ZHIPU_KEY_ENV = "ZHIPU_API_KEY"
"""Secret: Zhipu GLM API key (Key Vault ZHIPU-API-KEY)."""

AZURE_OPENAI_ENDPOINT_ENV = "AZURE_OPENAI_ENDPOINT"
"""Secret: Azure OpenAI (Foundry) endpoint (Key Vault AZURE-OPENAI-ENDPOINT)."""

AZURE_OPENAI_KEY_ENV = "AZURE_OPENAI_API_KEY"
"""Secret: Azure OpenAI (Foundry) key (Key Vault AZURE-OPENAI-API-KEY)."""

DATABASE_URL_ENV = "AUTOPILOT_DATABASE_URL"
"""Secret: Neon connection string (Key Vault AUTOPILOT-DATABASE-URL)."""

SMTP_PASSWORD_ENV = "AUTOPILOT_SMTP_PASSWORD"  # noqa: S105 â€” an env var name, not a password
"""Secret: Gmail app password for SMTP/IMAP (Key Vault AUTOPILOT-SMTP-PASSWORD)."""

logger = get_logger("settings")

DESKTOP_REGISTRY_NAME = module_value("settings", "desktop_registry_name")
"""Default (desktop) MCP registry."""

REMOTE_REGISTRY_NAME = module_value("settings", "remote_registry_name")
"""Overlay of the desktop registry in remote mode: the payment-flow intake on the cloud node, the rest on the PC."""

SECRET_ENV_TO_VAULT = module_value("settings", "secret_vault_names")
"""Secret env names and the Key Vault secret each one falls back to."""

AZ_TIMEOUT_SECONDS = module_value("settings", "az_timeout_seconds")
"""Timeout for one `az keyvault secret show` call."""

AZ_INSTALL_PATHS = tuple(module_value("settings", "az_install_paths"))
"""Where the Azure CLI MSI installs `az.cmd`; used when it was installed after the engine started (stale PATH)."""

INSTALL_LANGUAGE_FILE = "install_language"
"""Marker the installer writes in the data dir with the language picked at install time (`en` or `es`)."""

INSTALL_LANGUAGES = ("en", "es")
"""Languages the installer can set."""

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
"""Windows flag so console tools (az.cmd, powershell) never flash a CMD window from the windowless engine."""


def _apply_installer_language() -> None:
    """Apply the language picked in the installer once: write it to the user `.env`, then delete the marker."""
    marker = data_dir() / INSTALL_LANGUAGE_FILE
    if not marker.is_file():
        return
    try:
        language = marker.read_text(encoding="ascii", errors="ignore").strip().lower()
        if language in INSTALL_LANGUAGES:
            env_path = data_dir() / ".env"
            env_path.touch(exist_ok=True)
            set_key(str(env_path), LANGUAGE_ENV, language, quote_mode="never")
            os.environ[LANGUAGE_ENV] = language
            logger.info("Installer language applied: %s", language)
        marker.unlink()
    except OSError as exc:
        logger.warning("Installer language not applied: %s", exc)


def _load_layers() -> None:
    """Merge the config layers into `os.environ` without overriding existing values."""
    layers = [data_dir() / ".env", APP_DIR.parent / ".env", CONFIG_DIR / "autopilot.env"]
    for path in layers:
        if not path.is_file():
            continue
        try:
            values = dotenv_values(path)
        except OSError as exc:
            logger.warning("Cannot read config layer %s: %s", path, exc)
            continue
        for key, value in values.items():
            if value is not None and key not in os.environ:
                os.environ[key] = value
        logger.info("Config layer loaded: %s (%d keys)", path.name, len(values))


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean env var (`true/1/yes/on`)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    """Read an integer env var, falling back to `default` when invalid."""
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        logger.warning("Invalid integer for %s=%r; using %d", name, raw, default)
        return default


def _env_choice(name: str, choices: tuple[str, ...], default: str) -> str:
    """Read an env var restricted to `choices` (case-insensitive), falling back to `default`."""
    raw = os.getenv(name, "").strip().lower()
    if raw and raw not in choices:
        logger.warning("Invalid %s=%r (expected %s); using %s", name, raw, "/".join(choices), default)
    return raw if raw in choices else default


def _env_list(name: str) -> list[str]:
    """Read a `;`-separated env var as a list of non-empty items."""
    return [item.strip() for item in os.getenv(name, "").split(";") if item.strip()]


class UserProfile(BaseModel):
    """Personalization shared by the agent prompt and the UI."""

    name: str = Field(default="", description="How Autopilot addresses the user.")
    email: str = Field(default="", description="Address that receives activity notifications.")
    language: str = Field(default="es", description="Preferred reply language (ISO 639-1).")


class Settings(BaseModel):
    """Resolved non-secret Autopilot settings."""

    model: str = Field(description="Default `provider:model` that drives the agent loop.")
    models: list[str] = Field(description="Selectable `provider:model` ids shown in the model picker.")
    fallback_model: str = Field(description="`provider:model` a run switches to once when its model fails (connection, timeout, missing key); empty disables it.")
    azure_openai_api_version: str = Field(description="Azure OpenAI Chat Completions api-version.")
    openai_responses_models: list[str] = Field(description="Azure OpenAI deployments called through the Responses API (models whose tool calling is Responses-only).")
    max_tokens: int = Field(description="Max output tokens per Claude call.")
    max_steps: int = Field(description="Max tool-use iterations per run.")
    approval_timeout_seconds: int = Field(description="How long a run waits for an approval decision.")
    tool_result_max_chars: int = Field(description="Tool output is truncated to this size before Claude sees it.")
    max_tool_timeout_seconds: int = Field(description="Ceiling for a connector's own `tool_timeout_seconds` in the MCP registry.")
    report_language: str = Field(description="Language of reconciliation results: 'en', or 'es' only when the user asks for Spanish.")
    bank_charge_keywords: list[str] = Field(description="Words that mark an unmatched bank movement as a bank charge.")
    flow_stale_batch_minutes: int = Field(description="An open payment-flow batch older than this is closed (interrupted pass).")
    flow_retry_after_minutes: int = Field(description="An email attachment still 'received' this long is extracted again.")
    flow_retry_batch: int = Field(description="Interrupted attachments retried per payment-flow pass.")
    blob_ingestion_enabled: bool = Field(description="Upload validated Gmail payment attachments to Blob Storage for Event Grid processing.")
    blob_account_url: str = Field(description="Blob Storage account endpoint used by the payment intake.")
    blob_raw_container: str = Field(description="Blob container for validated raw payment documents.")
    flow_reads_local_sources: bool = Field(
        description="This node can read the PC's reconciliation sources (local SQL Server, files); the cloud node cannot and leaves "
                    "the reconciliation to the desktop.")
    runtime_mode: str = Field(
        description="'local' = every connector runs on this PC; 'remote' = the heavy payment-flow intake runs on the cloud node "
                    "(mcp_servers.remote.json overlay).")
    cloud_url: str = Field(description="Base URL of the cloud node (Azure Container Apps) used in remote mode; `{cloud}` in the MCP registry.")
    reconcile_times: list[str] = Field(description="Local 'HH:MM' times of the scheduled payment intake + reconciliation (registry schedule `payment_reconciliation`).")
    mcp_watches_enabled: bool = Field(description="Run the registry's MCP tool watches; Cloud Run turns them off (its CPU is throttled between requests).")
    expose_mcp_servers: list[str] = Field(description="Registry servers this engine serves at /mcp/<server> for desktops in remote mode (cloud node only).")
    host: str = Field(description="Interface the local engine binds to.")
    port: int = Field(description="Port of the local engine.")
    vault_name: str = Field(description="Azure Key Vault used for secret fallback.")
    azure_tenant: str = Field(description="Entra tenant used by the first-run `az login` (the one that holds the Key Vault).")
    profile: UserProfile = Field(description="User personalization.")
    notify_activity: bool = Field(description="Email a summary of every completed run.")
    notify_watchers: bool = Field(description="Email watcher alerts automatically; off by default (alerts are on demand through send_activity_report).")
    notify_actions: str = Field(description="Per-action emails: 'changes' (actions that change something, denied or failed), 'all', or 'none'.")
    smtp_host: str = Field(description="SMTP server for notifications.")
    smtp_port: int = Field(description="SMTP port (STARTTLS).")
    smtp_user: str = Field(description="SMTP login (Gmail address).")
    imap_host: str = Field(description="IMAP server used by the email MCP server.")
    imap_mailbox: str = Field(description="Mailbox folder read by the email tools and the payment intake (Gmail's spam folder is never read).")
    email_subject_prefix: str = Field(description="Prefix of every email Autopilot sends (notifications, reports, notes to the user).")
    stt_model: str = Field(description="Gemini model that transcribes voice notes.")
    embedding_model: str = Field(description="Gemini embedding model for the Neon RAG.")
    embedding_dim: int = Field(description="Embedding dimension stored in pgvector.")
    rag_enabled: bool = Field(description="Persist memory and documents in Neon (schema autopilot).")
    memory_redact_pii: bool = Field(description="Redact emails, phones, IDs, cards and API keys before writing memory to Neon.")
    workspace_roots: list[str] = Field(description="Folders the workspace MCP server may read and edit.")
    watch_folders: list[str] = Field(description="Folders watched for new or changed files.")
    watch_interval_seconds: int = Field(description="Polling interval of the folder and health watchers.")
    ignite_watch_enabled: bool = Field(description="Poll ignite.extractions in Neon and email each new file.")
    ignite_watch_interval_seconds: int = Field(description="Polling interval of the Ignite API watcher.")
    disk_alert_percent: int = Field(description="Disk usage that triggers a health alert.")
    memory_alert_percent: int = Field(description="RAM usage that triggers a health alert.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load the config layers once and return the resolved settings."""
    _apply_installer_language()
    _load_layers()
    home = Path.home()
    default_roots = [str(home / "Documents"), str(home / "Downloads"), str(home / "OneDrive")]
    settings = Settings(
        model=os.getenv("AUTOPILOT_MODEL", "gemini:gemini-3.8-flash"),
        models=[item.strip() for item in os.getenv("AUTOPILOT_MODELS", "gemini:gemini-3.8-flash").split(",") if item.strip()],
        fallback_model=os.getenv("AUTOPILOT_FALLBACK_MODEL", "").strip(),
        azure_openai_api_version=os.getenv("AUTOPILOT_AZURE_OPENAI_API_VERSION", "2024-10-21"),
        openai_responses_models=[
            item.strip() for item in os.getenv("AUTOPILOT_OPENAI_RESPONSES_MODELS", "gpt-6.1-sol").split(",") if item.strip()
        ],
        max_tokens=_env_int("AUTOPILOT_MAX_TOKENS", 8192),
        max_steps=_env_int("AUTOPILOT_MAX_STEPS", 25),
        approval_timeout_seconds=_env_int("AUTOPILOT_APPROVAL_TIMEOUT_SECONDS", 900),
        tool_result_max_chars=_env_int("AUTOPILOT_TOOL_RESULT_MAX_CHARS", 20000),
        max_tool_timeout_seconds=_env_int("AUTOPILOT_MAX_TOOL_TIMEOUT_SECONDS", 1800),
        report_language=_env_choice("AUTOPILOT_REPORT_LANGUAGE", ("en", "es"), "en"),
        bank_charge_keywords=_env_list("AUTOPILOT_BANK_CHARGE_KEYWORDS"),
        flow_stale_batch_minutes=_env_int("AUTOPILOT_FLOW_STALE_BATCH_MINUTES", 30),
        flow_retry_after_minutes=_env_int("AUTOPILOT_FLOW_RETRY_AFTER_MINUTES", 10),
        flow_retry_batch=_env_int("AUTOPILOT_FLOW_RETRY_BATCH", 5),
        blob_ingestion_enabled=_env_bool("AUTOPILOT_BLOB_INGESTION_ENABLED", False),
        blob_account_url=os.getenv("AUTOPILOT_BLOB_ACCOUNT_URL", "").strip().rstrip("/"),
        blob_raw_container=os.getenv("AUTOPILOT_BLOB_RAW_CONTAINER", "").strip(),
        flow_reads_local_sources=_env_bool("AUTOPILOT_FLOW_READS_LOCAL_SOURCES", True),
        runtime_mode=_env_choice("AUTOPILOT_RUNTIME_MODE", ("local", "remote"), "local"),
        cloud_url=os.getenv("AUTOPILOT_CLOUD_URL", "").strip().rstrip("/"),
        reconcile_times=_env_list("AUTOPILOT_RECONCILE_TIMES"),
        mcp_watches_enabled=_env_bool("AUTOPILOT_MCP_WATCHES_ENABLED", True),
        expose_mcp_servers=_env_list("AUTOPILOT_EXPOSE_MCP_SERVERS"),
        host=os.getenv("AUTOPILOT_HOST", "127.0.0.1"),
        port=_env_int("AUTOPILOT_PORT", 8765),
        vault_name=os.getenv("AUTOPILOT_VAULT_NAME", "kvigniteautopilot"),
        azure_tenant=os.getenv("AUTOPILOT_AZURE_TENANT", ""),
        profile=UserProfile(
            name=os.getenv("AUTOPILOT_USER_NAME", ""),
            email=os.getenv("AUTOPILOT_USER_EMAIL", ""),
            language=os.getenv(LANGUAGE_ENV, "es"),
        ),
        notify_activity=_env_bool("AUTOPILOT_NOTIFY_ACTIVITY", True),
        notify_watchers=_env_bool("AUTOPILOT_NOTIFY_WATCHERS", False),
        notify_actions=_env_choice("AUTOPILOT_NOTIFY_ACTIONS", ("changes", "all", "none"), "changes"),
        smtp_host=os.getenv("AUTOPILOT_SMTP_HOST", "smtp.gmail.com"),
        smtp_port=_env_int("AUTOPILOT_SMTP_PORT", 587),
        smtp_user=os.getenv("AUTOPILOT_SMTP_USER", os.getenv("AUTOPILOT_USER_EMAIL", "")),
        imap_host=os.getenv("AUTOPILOT_IMAP_HOST", "imap.gmail.com"),
        imap_mailbox=os.getenv("AUTOPILOT_IMAP_MAILBOX", "INBOX"),
        email_subject_prefix=os.getenv("AUTOPILOT_EMAIL_SUBJECT_PREFIX", "[Ignite Autopilot]"),
        stt_model=os.getenv("AUTOPILOT_STT_MODEL", "gemini-3.8-flash"),
        embedding_model=os.getenv("AUTOPILOT_EMBEDDING_MODEL", "gemini-embedding-001"),
        embedding_dim=_env_int("AUTOPILOT_EMBEDDING_DIM", 768),
        rag_enabled=_env_bool("AUTOPILOT_RAG_ENABLED", True),
        memory_redact_pii=_env_bool("AUTOPILOT_MEMORY_REDACT_PII", True),
        workspace_roots=_env_list("AUTOPILOT_WORKSPACE_ROOTS") or default_roots,
        watch_folders=_env_list("AUTOPILOT_WATCH_FOLDERS") or [str(home / "Downloads")],
        watch_interval_seconds=_env_int("AUTOPILOT_WATCH_INTERVAL_SECONDS", 60),
        ignite_watch_enabled=_env_bool("AUTOPILOT_IGNITE_WATCH_ENABLED", True),
        ignite_watch_interval_seconds=_env_int("AUTOPILOT_IGNITE_WATCH_INTERVAL_SECONDS", 120),
        disk_alert_percent=_env_int("AUTOPILOT_DISK_ALERT_PERCENT", 90),
        memory_alert_percent=_env_int("AUTOPILOT_MEMORY_ALERT_PERCENT", 92),
    )
    logger.info("Settings resolved: model=%s port=%d rag=%s", settings.model, settings.port, settings.rag_enabled)
    return settings


def save_user_setting(name: str, value: str) -> None:
    """Persist a non-secret setting in the user `.env` (data dir) and apply it to this process.

    Raises:
        OSError: the user `.env` could not be written.
    """
    path = data_dir() / ".env"
    try:
        path.touch(exist_ok=True)
        set_key(str(path), name, value, quote_mode="never")
    except OSError as exc:
        logger.error("User setting %s not saved: %s", name, exc)
        raise
    os.environ[name] = value
    get_settings.cache_clear()
    logger.info("User setting %s saved", name)


def az_path() -> str:
    """Return the Azure CLI executable ('' when not installed), from PATH or its default install folder."""
    found = shutil.which("az")
    if found:
        return found
    return next((path for path in AZ_INSTALL_PATHS if Path(path).is_file()), "")


@lru_cache(maxsize=32)
def get_secret(env_name: str) -> str:
    """Return a secret from env or Key Vault; empty string when unavailable. Never logged."""
    value = os.getenv(env_name, "").strip()
    if value:
        return value
    if os.getenv(DISABLE_VAULT_ENV) == "1":
        return ""
    vault_secret = SECRET_ENV_TO_VAULT.get(env_name)
    az = az_path()
    if not vault_secret or not az:
        logger.warning("Secret %s not configured (no env, vault mapping or az CLI)", env_name)
        return ""
    vault = get_settings().vault_name
    try:
        proc = subprocess.run(
            [az, "keyvault", "secret", "show", "--vault-name", vault, "--name", vault_secret, "--query", "value", "-o", "tsv"],
            capture_output=True, text=True, timeout=AZ_TIMEOUT_SECONDS, check=False, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Key Vault lookup for %s failed: %s", env_name, exc)
        return ""
    if proc.returncode != 0:
        logger.warning("Key Vault has no usable %s (exit %d)", vault_secret, proc.returncode)
        return ""
    logger.info("Secret %s resolved from Key Vault", env_name)
    return proc.stdout.strip()


def database_url() -> str:
    """Return the Neon URL used for the `autopilot` schema."""
    return get_secret(DATABASE_URL_ENV)


def load_mcp_registry() -> dict:
    """Read the versioned registry (AUTOPILOT_MCP_REGISTRY, default `mcp_servers.json`), the remote overlay in remote mode,
    and the optional user registry in the data dir; each layer replaces whole server entries and whole `schedules`
    (named routines of MCP tool steps run at fixed local times).

    The cloud image sets AUTOPILOT_MCP_REGISTRY=mcp_servers.cloud.json: only connectors that run on Linux.
    """
    registry: dict = {"servers": {}, "schedules": {}}
    name = os.getenv(MCP_REGISTRY_ENV, "").strip() or DESKTOP_REGISTRY_NAME
    layers = [CONFIG_DIR / Path(name).name]
    settings = get_settings()
    if settings.runtime_mode == "remote" and Path(name).name == DESKTOP_REGISTRY_NAME:
        if settings.cloud_url:
            layers.append(CONFIG_DIR / REMOTE_REGISTRY_NAME)
        else:
            logger.warning("AUTOPILOT_RUNTIME_MODE=remote without AUTOPILOT_CLOUD_URL; every connector runs locally")
    layers.append(data_dir() / "mcp_servers.json")
    for path in layers:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("Invalid MCP registry %s: %s", path, exc)
            continue
        registry["servers"].update(data.get("servers", {}))
        registry["schedules"].update(data.get("schedules", {}))
        logger.info("MCP registry %s: %d servers, %d schedules", path.name, len(data.get("servers", {})), len(data.get("schedules", {})))
    return registry
