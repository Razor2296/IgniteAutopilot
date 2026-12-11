"""Publish completed Neon reconciliation results to Azure SQL in bounded batches."""

import json
import os
import struct

import psycopg
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential, ManagedIdentityCredential
from psycopg.types.json import Jsonb

from backend.core.module_config import module_value
from backend.core.paths import APP_DIR
from mcp_servers.shared.common import setup_server_logging

try:
    import pyodbc
except ImportError:
    pyodbc = None

logger = setup_server_logging("reconciliation_mirror")

AZURE_SQL_ENV = "AUTOPILOT_RECONCILIATION_AZURE_SQL"
"""Encrypted Azure SQL ODBC connection string without authentication parameters."""

MANAGED_IDENTITY_ENDPOINT_ENV = "IDENTITY_ENDPOINT"
"""Azure Container Apps managed identity endpoint."""

MANAGED_IDENTITY_CLIENT_ENV = "AZURE_CLIENT_ID"
"""Client ID of the user-assigned identity attached to the cloud node."""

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


def _connect_azure() -> "pyodbc.Connection":
    """Open Azure SQL using managed identity in Azure or the desktop CLI login.

    Raises:
        AzureError: An Entra access token could not be obtained.
        pyodbc.Error: Azure SQL could not be reached.
    """
    credential = (
        ManagedIdentityCredential(client_id=os.getenv(MANAGED_IDENTITY_CLIENT_ENV) or None)
        if os.getenv(MANAGED_IDENTITY_ENDPOINT_ENV)
        else AzureCliCredential()
    )
    with credential:
        token = credential.get_token(TOKEN_SCOPE).token.encode("utf-16-le")
    packed = struct.pack("<I", len(token)) + token
    azure = pyodbc.connect(os.environ[AZURE_SQL_ENV], attrs_before={TOKEN_ATTRIBUTE: packed}, timeout=CONNECT_TIMEOUT)
    azure.timeout = QUERY_TIMEOUT
    return azure


def publish_invoice_extractions(neon: psycopg.Connection) -> None:
    """Publish the two dbt extraction projections in one Azure transaction.

    Raises:
        OSError: The packaged dbt SQL resources could not be read.
        RuntimeError: The Azure SQL driver is unavailable.
        psycopg.Error: The Neon export views could not be read.
        pyodbc.Error: Azure rejected the snapshot.
        AzureError: An Entra access token could not be obtained.
    """
    if pyodbc is None:
        raise RuntimeError("Azure SQL extraction publication requires pyodbc.")
    snapshot = neon.execute(
        """select
            (select coalesce(jsonb_agg(payload::jsonb order by extraction_id), '[]'::jsonb)
             from rpt_conciliacion.rpt_azure_invoice_extractions)::text as extractions,
            (select coalesce(jsonb_agg(to_jsonb(i) order by extraction_id, item_number), '[]'::jsonb)
             from rpt_conciliacion.rpt_azure_invoice_extraction_items i)::text as items"""
    ).fetchone()
    sql = APP_DIR / "dbt_objects" / "sql" / "conciliacion_pagos"
    azure = _connect_azure()
    try:
        azure.execute((sql / "05_invoice_extraction_mirror.sql").read_text(encoding="utf-8"), snapshot["extractions"])
        azure.execute((sql / "06_invoice_extraction_items.sql").read_text(encoding="utf-8"), snapshot["items"])
        azure.commit()
    finally:
        azure.close()
    logger.info("Published and verified the invoice extraction and item snapshots in Azure SQL")


def _write_snapshot(cursor, run: dict, is_test: bool) -> None:
    """Upsert one version and verify the full stored result before committing.

    Raises:
        RuntimeError: The stored version or its contents do not match the source.
        ValueError: Azure returned malformed JSON.
        pyodbc.Error: Azure SQL rejected the snapshot.
    """
    outcomes = json.dumps(run["outcomes"], ensure_ascii=False, default=str)
    version = run["mirror_version"]
    counters = (run["matched"], run["review"], run["pending"], run["unidentified"])
    cursor.execute(
        """update mirror.reconciliation_runs with (updlock, holdlock)
              set outcomes = ?, mirror_version = ?, matched = ?, review = ?, pending = ?, unidentified = ?
            where run_id = ? and is_test = ? and mirror_version <= ?;
           if not exists (select 1 from mirror.reconciliation_runs with (updlock, holdlock) where run_id = ?)
               insert into mirror.reconciliation_runs
                   (run_id, finished_at, matched, review, pending, unidentified, outcomes, is_test, mirror_version)
               values (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        outcomes, version, *counters, run["id"], is_test, version, run["id"],
        run["id"], run["finished_at"].isoformat(), *counters, outcomes, is_test, version,
    )
    stored = cursor.execute(
        """select is_test, mirror_version, matched, review, pending, unidentified, outcomes
           from mirror.reconciliation_runs where run_id = ?""", run["id"],
    ).fetchone()
    if (stored is None or tuple(stored[:6]) != (is_test, version, *counters)
            or json.loads(stored[6]) != json.loads(outcomes)):
        raise RuntimeError("Azure SQL did not confirm the requested reconciliation snapshot.")


def _commit_snapshots(runs: list[dict], *, is_test: bool) -> None:
    """Write and verify an Azure batch before allowing the caller to acknowledge it in Neon.

    Raises:
        RuntimeError: The stored snapshot differs from the source.
        ValueError: Azure returned malformed JSON.
        pyodbc.Error: The connection, write, or commit failed.
        AzureError: The Azure credential could not be obtained.
    """
    azure = _connect_azure()
    try:
        cursor = azure.cursor()
        for run in runs:
            _write_snapshot(cursor, run, is_test=is_test)
        azure.commit()
    finally:
        azure.close()


def publish_test_run(neon: psycopg.Connection, run_id: str) -> bool:
    """Mirror or re-verify one explicitly selected test by its existing run ID."""
    if pyodbc is None or not enabled():
        return False
    try:
        run = neon.execute(
            """select r.id::text as id, coalesce(r.finished_at, r.started_at) as finished_at,
                      r.matched, r.review, r.pending, r.unidentified, r.mirror_version,
                      coalesce((select jsonb_agg(m.details || jsonb_build_object(
                          'outcome', m.outcome, 'score', m.score, 'invoice_number', m.invoice_number,
                          'invoice_total', m.invoice_total, 'payment_amount', m.payment_amount
                      ) order by m.id) from ignite_flow.reconciliation_matches m where m.run_id = r.id), '[]'::jsonb) as outcomes
               from ignite_flow.reconciliation_runs r
               where r.id = %s and r.es_prueba and r.status = 'done' and r.report_ready""",
            (run_id,),
        ).fetchone()
        if run is None:
            return False
        _commit_snapshots([run], is_test=True)
        neon.execute(
            """update ignite_flow.reconciliation_runs set azure_mirror_pending = false
               where id = %s and es_prueba and mirror_version = %s""",
            (run_id, run["mirror_version"]),
        )
        return True
    except (*MIRROR_ERRORS, RuntimeError, ValueError) as exc:
        logger.warning("Azure SQL test mirror remains pending for %s (%s)", run_id, type(exc).__name__)
        return False


def publish_pending(neon: psycopg.Connection, *, refresh_extractions: bool = True) -> None:
    """Publish completed operational snapshots and acknowledge only the versions that committed."""
    if pyodbc is None:
        logger.warning("Azure SQL mirror requires the pyodbc desktop dependency")
        return
    try:
        runs = neon.execute(
            """select run_id as id, finished_at, matched, review, pending, unidentified, outcomes, mirror_version
               from rpt_conciliacion.rpt_flow_lotes_publicables
               order by finished_at, run_id limit %s""", (BATCH_SIZE,),
        ).fetchall()
        if not runs:
            return
        if refresh_extractions:
            publish_invoice_extractions(neon)
        _commit_snapshots(runs, is_test=False)
        for run in runs:
            neon.execute(
                """update ignite_flow.reconciliation_runs r set azure_mirror_pending = false
                   from rpt_conciliacion.rpt_flow_lotes_publicables pending
                   where r.id = %s and pending.run_id = r.id::text and r.mirror_version = %s and pending.outcomes = %s""",
                (run["id"], run["mirror_version"], Jsonb(run["outcomes"])),
            )
        logger.info("Published %d completed reconciliation run(s) to Azure SQL", len(runs))
    except (*MIRROR_ERRORS, OSError, RuntimeError, ValueError) as exc:
        logger.warning("Azure SQL reconciliation mirror remains pending (%s)", type(exc).__name__)
