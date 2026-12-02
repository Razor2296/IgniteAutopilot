"""Publish completed Neon reconciliation results to Azure SQL in bounded batches."""

import json
import os
import struct

import psycopg
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential

from backend.core.module_config import module_value
from mcp_servers.shared.common import setup_server_logging

try:
    import pyodbc
except ImportError:
    pyodbc = None

logger = setup_server_logging("reconciliation_mirror")

AZURE_SQL_ENV = "AUTOPILOT_RECONCILIATION_AZURE_SQL"
"""Encrypted Azure SQL ODBC connection string without authentication parameters."""

TOKEN_SCOPE = module_value("reconciliation_mirror", "token_scope")
"""Microsoft Entra scope for Azure SQL."""

TOKEN_ATTRIBUTE = 1256
"""ODBC SQL_COPT_SS_ACCESS_TOKEN connection attribute."""

BATCH_SIZE = module_value("reconciliation_mirror", "batch_size")
"""Maximum number of completed runs published per pass."""

CONNECT_TIMEOUT = module_value("reconciliation_mirror", "connect_timeout")
"""Azure SQL login timeout in seconds."""

QUERY_TIMEOUT = module_value("reconciliation_mirror", "query_timeout")
"""Timeout in seconds for queries after Azure SQL accepts a connection."""

MIRROR_ERRORS = (psycopg.Error, AzureError) + ((pyodbc.Error,) if pyodbc is not None else ())
"""Retryable database and authentication failures."""


def enabled() -> bool:
    """Whether this desktop is configured to publish reconciliation runs."""
    return bool(os.getenv(AZURE_SQL_ENV, "").strip())


def publish_pending(neon: psycopg.Connection) -> None:
    """Copy pending runs and acknowledge them only after the Azure transaction commits."""
    if pyodbc is None:
        logger.warning("Azure SQL mirror requires the pyodbc desktop dependency")
        return
    try:
        runs = neon.execute(
            """select id::text as id, finished_at, matched, review, pending, unidentified
                 from ignite_flow.reconciliation_runs
                where azure_mirror_pending and status = 'done'
                order by finished_at, id limit %s""", (BATCH_SIZE,),
        ).fetchall()
        if not runs:
            return
        with AzureCliCredential() as credential:
            token = credential.get_token(TOKEN_SCOPE).token.encode("utf-16-le")
        packed = struct.pack("<I", len(token)) + token
        azure = pyodbc.connect(os.environ[AZURE_SQL_ENV], attrs_before={TOKEN_ATTRIBUTE: packed}, timeout=CONNECT_TIMEOUT)
        try:
            azure.timeout = QUERY_TIMEOUT
            cursor = azure.cursor()
            for run in runs:
                outcomes = neon.execute(
                    """select outcome, score, invoice_number, invoice_total::text, payment_amount::text
                         from ignite_flow.reconciliation_matches where run_id = %s order by id""", (run["id"],),
                ).fetchall()
                cursor.execute(
                    """insert into mirror.reconciliation_runs
                           (run_id, finished_at, matched, review, pending, unidentified, outcomes)
                       select ?, ?, ?, ?, ?, ?, ?
                       where not exists (select 1 from mirror.reconciliation_runs with (updlock, holdlock) where run_id = ?)""",
                    run["id"], run["finished_at"].isoformat(), run["matched"], run["review"], run["pending"], run["unidentified"],
                    json.dumps(outcomes, ensure_ascii=False), run["id"],
                )
            azure.commit()
        finally:
            azure.close()
        neon.execute("update ignite_flow.reconciliation_runs set azure_mirror_pending = false where id = any(%s::uuid[])",
                     ([run["id"] for run in runs],))
        logger.info("Published %d completed reconciliation run(s) to Azure SQL", len(runs))
    except MIRROR_ERRORS as exc:
        logger.warning("Azure SQL reconciliation mirror remains pending (%s)", type(exc).__name__)
