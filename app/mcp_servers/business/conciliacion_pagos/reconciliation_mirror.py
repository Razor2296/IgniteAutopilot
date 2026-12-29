"""Publish completed Neon reconciliation results to Azure SQL in bounded batches."""

import asyncio
import json
import os
import re
import subprocess
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential, ManagedIdentityCredential
from psycopg.types.json import Jsonb

try:
    import pyodbc
except ImportError:
    pyodbc = None

from backend.core.module_config import module_value
from backend.core.settings import NO_WINDOW
from mcp_servers.business.conciliacion_pagos.flow_store import runtime_sql
from mcp_servers.business.conciliacion_pagos.reconciliation import DBT_PROJECT, DBT_TIMEOUT_SECONDS, dbt_executable
from mcp_servers.shared.common import setup_server_logging

logger = setup_server_logging("reconciliation_mirror")

_warmup: ContextVar[asyncio.Task | None] = ContextVar("azure_mirror_warmup", default=None)
"""One optional connection attempt shared by intake and matching in a single run."""

ACCESS_TOKEN_ATTRIBUTE = module_value("reconciliation_mirror", "access_token_attribute", use_case="conciliacion_pagos")
"""SQL_COPT_SS_ACCESS_TOKEN for Microsoft's SQL Server ODBC driver."""

AZURE_SQL_ENV = "AUTOPILOT_RECONCILIATION_AZURE_SQL"
"""Encrypted Azure SQL ODBC connection string without authentication parameters."""

MANAGED_IDENTITY_ENDPOINT_ENV = "IDENTITY_ENDPOINT"
"""Azure Container Apps managed identity endpoint."""

MANAGED_IDENTITY_CLIENT_ENV = "AZURE_CLIENT_ID"
"""Client ID of the user-assigned identity attached to the cloud node."""

TOKEN_SCOPE = module_value("reconciliation_mirror", "token_scope", use_case="conciliacion_pagos")
"""Microsoft Entra scope for Azure SQL."""

BATCH_SIZE = module_value("reconciliation_mirror", "batch_size", use_case="conciliacion_pagos")
"""Maximum number of completed runs published per pass."""

CONNECT_TIMEOUT = module_value("reconciliation_mirror", "connect_timeout", use_case="conciliacion_pagos")
"""Azure SQL login timeout in seconds."""

QUERY_TIMEOUT = module_value("reconciliation_mirror", "query_timeout", use_case="conciliacion_pagos")
"""Timeout in seconds for queries after Azure SQL accepts a connection."""

PAYLOAD_CHUNK_SIZE = module_value("reconciliation_mirror", "payload_chunk_size", use_case="conciliacion_pagos")
"""Characters per dbt payload environment variable."""

RETRY_DELAY_SECONDS = module_value("reconciliation_mirror", "retry_delay_seconds", use_case="conciliacion_pagos")
"""Delay before replaying an idempotent dbt transaction after a driver failure."""

RETRY_SQLSTATES = frozenset(module_value("reconciliation_mirror", "retry_sqlstates", use_case="conciliacion_pagos"))
"""Driver states eligible for one immediate publication retry."""

MIRROR_ERRORS = (psycopg.Error, AzureError)
"""Retryable database and authentication failures."""


class MirrorConfigurationError(RuntimeError):
    """The reporting runtime needs configuration or dependency repair."""


class MissingMirrorDriver(MirrorConfigurationError):
    """The isolated dbt runtime cannot load the SQL Server Python adapter."""


def enabled() -> bool:
    """Whether Azure SQL reporting is configured for this product environment."""
    return bool(os.getenv(AZURE_SQL_ENV, "").strip())


def publishes_locally() -> bool:
    """True only on the cloud node, which authenticates to Azure SQL with managed identity.

    Desktop and remote-mode PCs keep the connection string for configuration detection but must
    not open Azure SQL themselves: home IPs change and the POC firewall allows Azure services only.
    Those runtimes leave `azure_mirror_pending` and call `publish_reconciliation_mirrors` on the cloud.
    """
    return enabled() and bool(os.getenv(MANAGED_IDENTITY_ENDPOINT_ENV, "").strip())


def _wake_database() -> None:
    """Open and immediately close an authenticated connection. Only dbt publishes data."""
    if pyodbc is None:
        logger.warning("Azure SQL warm-up skipped because the ODBC adapter is unavailable")
        return
    try:
        token = _azure_dbt_credentials()["DBT_ENV_SECRET_AZURE_MIRROR_TOKEN"].encode("utf-16-le")
        attribute = len(token).to_bytes(4, "little") + token
        for attempt in range(2):
            try:
                connection = pyodbc.connect(os.environ[AZURE_SQL_ENV], timeout=CONNECT_TIMEOUT,
                                             attrs_before={ACCESS_TOKEN_ATTRIBUTE: attribute}, autocommit=True)
                connection.close()
                logger.info("Azure SQL is ready for reconciliation publication")
                return
            except pyodbc.Error as exc:
                if attempt or not exc.args or exc.args[0] not in RETRY_SQLSTATES:
                    raise
                time.sleep(RETRY_DELAY_SECONDS)
    except Exception as exc:
        # Readiness is advisory. Preserve the final dbt attempt even on driver or identity failures.
        logger.warning(*publication_failure_log("warmup", exc))


@asynccontextmanager
async def readiness_scope():
    """Keep readiness local to the current reconciliation, including nested inbox processing."""
    token = _warmup.set(_warmup.get())
    try:
        yield
    finally:
        _warmup.reset(token)


def start_warmup() -> None:
    """Overlap connection startup with extraction without waking SQL on empty polls."""
    if publishes_locally() and _warmup.get() is None:
        _warmup.set(asyncio.create_task(asyncio.to_thread(_wake_database)))


async def wait_for_warmup() -> None:
    """Join the optional connection attempt only once the report is ready for publication."""
    task = _warmup.get()
    if task is not None:
        await task


def publication_failure_log(phase: str, exc: Exception, run_id: str = "") -> tuple[str, ...]:
    """Build a log entry with the failed phase and database codes without connection details."""
    state = getattr(exc, "sqlstate", None)
    if not state and exc.args and isinstance(exc.args[0], str) and re.fullmatch(r"[A-Z0-9]{5}", exc.args[0]):
        state = exc.args[0]
    native = re.findall(r"\((-?\d+)\)(?=\s*(?:\(|;|$))", exc.args[1]) if len(exc.args) > 1 and isinstance(exc.args[1], str) else []
    return ("Azure SQL publication failed: phase=%s run_id=%s exception=%s sqlstate=%s native_codes=%s",
            phase, run_id or "-", type(exc).__name__, state or "-", ",".join(native) or "-")


def _azure_dbt_credentials() -> dict[str, str]:
    """Translate the configured Azure SQL destination and Entra token to the dbt profile."""
    fields = {key.strip().casefold(): value.strip().strip("{}")
              for key, value in re.findall(r"([^=;]+)=([^;]+)", os.environ[AZURE_SQL_ENV])}
    if not all(fields.get(key) for key in ("server", "driver", "database")):
        raise MirrorConfigurationError("Incomplete Azure SQL reporting connection settings")
    server, _, port = fields["server"].removeprefix("tcp:").partition(",")
    credential = (
        ManagedIdentityCredential(client_id=os.getenv(MANAGED_IDENTITY_CLIENT_ENV) or None)
        if os.getenv(MANAGED_IDENTITY_ENDPOINT_ENV)
        else AzureCliCredential()
    )
    with credential:
        token = credential.get_token(TOKEN_SCOPE).token
    env = {
        "DBT_AZURE_MIRROR_DRIVER": fields["driver"],
        "DBT_AZURE_MIRROR_SERVER": server,
        "DBT_AZURE_MIRROR_DATABASE": fields["database"],
        "DBT_AZURE_MIRROR_CONNECT_TIMEOUT": str(CONNECT_TIMEOUT),
        "DBT_AZURE_MIRROR_QUERY_TIMEOUT": str(QUERY_TIMEOUT),
        "DBT_ENV_SECRET_AZURE_MIRROR_TOKEN": token,
    }
    if port:
        env["DBT_AZURE_MIRROR_PORT"] = port
    return env


def _publish_dbt(stage: str, payload: str, *, retry: bool = True) -> None:
    """Execute the Azure dbt operation and leave the run pending on any failure.

    Raises:
        RuntimeError: The Azure dbt target is unavailable or did not commit.
        AzureError: The Microsoft Entra token could not be obtained.
    """
    executable = dbt_executable()
    if not executable:
        raise MirrorConfigurationError("The Azure SQL mirror requires the dbt executable.")
    try:
        env = {**os.environ, **_azure_dbt_credentials()}
        env["DBT_AZURE_MIRROR_CHUNK_SIZE"] = str(PAYLOAD_CHUNK_SIZE)
        env["DBT_SEND_ANONYMOUS_USAGE_STATS"] = "false"
        # Resolve the container's dbt symlink first. Resolving Python itself would bypass its venv.
        python = Path(executable).resolve().with_name("python.exe" if os.name == "nt" else "python")
        launcher = DBT_PROJECT / "scripts" / "run_azure_mirror_dbt.py"
        with TemporaryDirectory(prefix="autopilot-dbt-mirror-") as artifacts:
            result = subprocess.run(
                [str(python), str(launcher), "run-operation", "publish_azure_reconciliation_mirror", "--target", "azure_mirror",
                 "--project-dir", str(DBT_PROJECT), "--profiles-dir", str(DBT_PROJECT),
                 "--target-path", artifacts, "--log-path", artifacts, "--args", f"stage: {stage}"],
                env=env, input=payload.encode("utf-8"), capture_output=True, timeout=DBT_TIMEOUT_SECONDS,
                check=False, creationflags=NO_WINDOW,
            )
    except (OSError, KeyError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"The Azure SQL dbt {stage} operation could not complete.") from exc
    if result.returncode:
        if re.search(rb"(?:No module named ['\x60]pyodbc['\x60]|optional dependency ['\x60]pyodbc['\x60] is not installed)",
                     result.stdout + result.stderr):
            logger.error("Azure SQL dbt operation failed: stage=%s missing_module=pyodbc", stage)
            raise MissingMirrorDriver("The dbt environment requires pyodbc.")
        detail = result.stdout.decode("utf-8", errors="replace")
        state = re.search(r"\[([A-Z0-9]{5})\]", detail)
        sqlstate = state[1] if state else "-"
        missing_module = re.search(rb"ModuleNotFoundError: No module named '([\w.]+)'", result.stderr or b"")
        logger.warning("Azure SQL dbt operation failed: stage=%s exit_code=%s sqlstate=%s missing_module=%s",
                       stage, result.returncode, sqlstate, missing_module[1].decode("ascii") if missing_module else "-")
        if retry and sqlstate in RETRY_SQLSTATES:
            time.sleep(RETRY_DELAY_SECONDS)
            _publish_dbt(stage, payload, retry=False)
            return
        raise RuntimeError(f"The Azure SQL dbt {stage} operation failed.")


def publish_invoice_extractions(neon: psycopg.Connection, run_id: str) -> None:
    """Publish both Neon dbt extraction projections via one Azure dbt transaction.

    Cache-only tests may omit extraction IDs. Those runs still resolve through the
    saved invoice hash or invoice number before the Azure write.

    Raises:
        RuntimeError: The dbt operation could not complete.
        psycopg.Error: The Neon export views could not be read.
        AzureError: An Entra access token could not be obtained.
    """
    snapshot = neon.execute(
        runtime_sql("publish_invoice_extractions"),
        (run_id,),
    ).fetchone()
    if not snapshot:
        logger.info("No linked invoice extractions for run %s", run_id)
        return
    if snapshot["missing_inputs"]:
        logger.warning("Invoice detail pending for test %s (%s unresolved inputs)", run_id, snapshot["missing_inputs"])
        raise RuntimeError(f"Azure mirror pending for {run_id}: {snapshot['missing_inputs']} invoices lack linked items.")
    _publish_dbt("invoices", snapshot["payload"])
    logger.info("Published and verified invoice extractions and items for run %s", run_id)


def _commit_snapshots(runs: list[dict], *, is_test: bool) -> None:
    """Ask dbt to write and verify the requested Azure run versions."""
    payload = json.dumps([{**run, "is_test": is_test} for run in runs], ensure_ascii=True, default=str)
    _publish_dbt("runs", payload)


def publish_test_run(neon: psycopg.Connection, run_id: str) -> bool:
    """Mirror or re-verify one explicitly selected test by its existing run ID."""
    return run_id in publish_test_runs(neon, run_id)


def publish_test_runs(neon: psycopg.Connection, run_id: str | None = None, *,
                      raise_on_error: bool = False) -> set[str]:
    """Publish one saved test by id. Open-ended sweeps are refused so historical lots stay pending."""
    confirmed = set()
    if not publishes_locally() or not run_id:
        if not run_id:
            logger.warning("Refusing Azure SQL test publication without an explicit run_id")
        return confirmed
    try:
        runs = neon.execute(
            runtime_sql("test_snapshot"),
            {"id": run_id},
        ).fetchall()
        if not runs:
            return confirmed
        # An earlier client may have acknowledged matches without their invoice lines.
        # Keep this version pending even if Azure fails after the invoice write.
        neon.execute(runtime_sql("defer_incomplete_test"), (run_id, runs[0]["mirror_version"]))
        publish_invoice_extractions(neon, run_id)
        _commit_snapshots(runs, is_test=True)
        for run in runs:
            acknowledged = neon.execute(
                runtime_sql("acknowledge_test"),
                (run["id"], run["mirror_version"]),
            )
            if acknowledged.rowcount == 1:
                confirmed.add(run["id"])
    except (*MIRROR_ERRORS, OSError, RuntimeError, ValueError) as exc:
        logger.warning(*publication_failure_log("test_reconciliation_run", exc, run_id or ""))
        if raise_on_error or isinstance(exc, MirrorConfigurationError):
            raise
    return confirmed


def publish_pending(neon: psycopg.Connection, *, refresh_extractions: bool = True,
                    run_id: str | None = None, priority_run_id: str | None = None,
                    raise_on_error: bool = False) -> set[str]:
    """Publish one operational run with its pending superseded ancestors as a single batch.

    `priority_run_id` is accepted as an alias of `run_id` for callers that already pass that name.
    Unrelated historical runs remain pending until explicitly requested.
    """
    acknowledged = set()
    target = (run_id or priority_run_id or "").strip()
    if not publishes_locally() or not target:
        if not target:
            logger.warning("Refusing Azure SQL operational publication without an explicit run_id")
        return acknowledged
    phase = "load_pending_runs"
    try:
        runs = neon.execute(
            runtime_sql("operational_snapshot"), (target,),
        ).fetchall()
        if not runs:
            return acknowledged
        phase = "refresh_extractions"
        if refresh_extractions:
            publish_invoice_extractions(neon, target)
        phase = "operational_reconciliation_runs"
        _commit_snapshots(runs, is_test=False)
        phase = "acknowledge_operational_runs"
        with neon.transaction():
            for run in runs:
                cursor = neon.execute(
                    runtime_sql("acknowledge_snapshot"),
                    (run["id"], run["mirror_version"], Jsonb(run["outcomes"])),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("The saved version changed before publication was acknowledged.")
        acknowledged.update(run["id"] for run in runs)
        logger.info("Published reconciliation run %s to Azure SQL", target)
    except (*MIRROR_ERRORS, OSError, RuntimeError, ValueError) as exc:
        logger.warning(*publication_failure_log(phase, exc, target))
        if raise_on_error:
            raise
    return acknowledged
