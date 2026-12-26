"""Shared Neon schema: the payment-documents flow across Ignite API, Ignite Chat and Autopilot.

Relations (integrity enforced with foreign keys):

    batches ──< inbound_messages ──< documents ──< extractions >── Ignite API extraction records
    reconciliation_sources ──< reconciliation_runs >── batches
    reconciliation_runs ──< reconciliation_matches >── documents (invoice side and payment side)

Each product writes rows with its own `product` (autopilot | chat | api). Documents are unique by
SHA-256, so the same file arriving by email, through Ignite Chat or dropped in a folder is one row.
Ignite API owns the original extraction records. Rows here reference them (`on delete set null`) and the
link is filled as soon as Ignite API's asynchronous persistence has written the extraction.
All functions are synchronous (psycopg); callers run them in a thread.
"""

import json
import logging
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import date, datetime
from functools import cache
from pathlib import Path
from typing import Any

import psycopg
import yaml
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from backend.core.ignite_rows import normalize_rows
from backend.core.module_config import module_value
from backend.core.paths import APP_DIR
from backend.core.settings import database_url

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = module_value("flow_store", "connect_timeout_seconds")
"""Timeout of one Neon connection."""

LINK_WINDOW_MINUTES = module_value("flow_store", "link_window_minutes")
"""How long after a flow document an Ignite API extraction may appear to be linked to it.

Ignite API stores its temporary upload name, so the link uses size, template, extension and time."""

MEDIA_CATEGORIES = module_value("flow_store", "media_categories")
"""File extensions of each media category (image, video, audio, pdf, office, spreadsheet, text); also MIME prefixes."""

MEDIA_CATEGORY_OTHER = module_value("flow_store", "media_category_other")
"""Category of a file no other category claims."""

ADOPT_DELAY_MINUTES = module_value("flow_store", "adopt_delay_minutes")
"""Age an Ignite API extraction must reach before it counts as processed by another client (Autopilot's
own extractions are persisted asynchronously and get linked first)."""

DOCUMENT_STATUSES = ("received", "rejected", "extracted", "failed", "reconciled")
"""Lifecycle of a document in the flow."""

REJECT_REASONS = ("spam", "no_attachment", "not_payment", "corrupt", "virus", "unsupported", "duplicate")
"""Why a message or an attachment was not processed."""

PAYMENT_KINDS = ("factura", "estado_cuenta", "comprobante_pago", "pagos_excel")
"""Document kinds that take part in a payment reconciliation."""

FLOW_DBT_SQL_DIR = APP_DIR / "dbt_objects" / "sql" / "conciliacion_pagos"
"""dbt-owned SQL resources required by the runtime Ignite Flow schema bootstrap."""

TABLE_SCHEMA_SQL = (FLOW_DBT_SQL_DIR / "ignite_flow_schema.sql").read_text(encoding="utf-8")
"""Table and column DDL loaded from the dbt-owned runtime schema file."""

CONSTRAINTS_SQL = (FLOW_DBT_SQL_DIR / "ignite_flow_constraints.sql").read_text(encoding="utf-8")
"""Primary, foreign, unique and check constraints loaded from the companion dbt SQL file."""

SCHEMA_SQL = (f"{TABLE_SCHEMA_SQL}\n{CONSTRAINTS_SQL}\n"
              + (FLOW_DBT_SQL_DIR / "payment_approval.sql").read_text(encoding="utf-8"))
"""Apply table/column DDL first, then the separately maintained relational constraints."""

_origin: ContextVar[tuple[str, str]] = ContextVar("reconciliation_origin", default=("manual", "desktop"))


@asynccontextmanager
async def run_origin(initiator: str, scheduled: bool):
    """Propagate the invoking channel through asynchronous jobs and their database threads."""
    token = _origin.set(("scheduled", "system") if scheduled else ("manual", initiator or "desktop"))
    try:
        yield
    finally:
        _origin.reset(token)


def connect(read_only: bool = False) -> psycopg.Connection:
    """Open a Neon connection with the flow search path (raises RuntimeError when Neon is not configured).

    Raises:
        RuntimeError: AUTOPILOT_DATABASE_URL is missing.
        psycopg.Error: Neon is unreachable.
    """
    url = database_url()
    if not url:
        raise RuntimeError("Neon is not configured (AUTOPILOT-DATABASE-URL)")
    conn = psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS, row_factory=dict_row)
    conn.execute(runtime_sql("configure_session"))
    if read_only:
        conn.execute(runtime_sql("read_only"))
    return conn


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the shared schema, tables, foreign keys and views when missing (idempotent)."""
    conn.execute(SCHEMA_SQL)


def start_reconciliation_test(run_id: str, label: str, payment_sources: list[str],
                              fingerprint: str) -> dict[str, Any]:
    """Register a test in the shared reconciliation history before processing its files.

    Raises:
        RuntimeError: Neon is not configured.
        psycopg.Error: The audit record could not be created.
    """
    with connect() as conn, conn.transaction():
        ensure_schema(conn)
        conn.execute(
            runtime_sql("create_test"),
            (run_id, to_json({"test_label": label, "payment_sources": payment_sources, "input_fingerprint": fingerprint}), *_origin.get()),
        )
        row = conn.execute(
            runtime_sql("load_test"),
            (run_id,),
        ).fetchone()
        if not row or row["fingerprint"] != fingerprint:
            raise RuntimeError("The run ID already belongs to a different reconciliation request.")
        if row["status"] == "failed" and row.get("owner_decision") != "reject":
            conn.execute(runtime_sql("resume_test"), (run_id,))
            row["status"] = "waiting"
        return row


def stage_reconciliation_test(run_id: str, outcomes: list[dict[str, Any]], invoice_inputs: list[dict[str, Any]],
                              report_path: str, *, artifact: dict[str, str] | None = None) -> str:
    """Hold a finished proposal until the owner approves. The workbook stays unreleased and unpublished.

    Raises:
        RuntimeError: Neon is unconfigured or the test is missing or no longer waiting.
        psycopg.Error: The proposal could not be saved.
    """
    counts = {key: sum(item["outcome"] == key for item in outcomes)
              for key in ("matched", "review", "pending", "unidentified")}
    with connect() as conn, conn.transaction():
        cursor = conn.execute(
            runtime_sql("stage_reconciliation_test"),
            {**counts, "run_id": run_id, "report_path": report_path, "artifact": Jsonb(artifact or {}),
             "invoice_inputs": Jsonb(invoice_inputs, dumps=to_json), "outcomes": Jsonb(outcomes, dumps=to_json)},
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Reconciliation test is missing or already finished.")
        return cursor.fetchone()["approval_call"]


def staged_reconciliation_test(run_id: str) -> dict[str, Any] | None:
    """Return the proposal saved for an owner who has not decided yet.

    Raises:
        RuntimeError: Neon is unconfigured.
        psycopg.Error: The proposal could not be read.
    """
    with connect() as conn:
        row = conn.execute(
            runtime_sql("staged_reconciliation_test"),
            (run_id,),
        ).fetchone()
    if not row:
        return None
    summary = row["summary"]
    return {**(summary if isinstance(summary, dict) else json.loads(summary)), "started_at": row["started_at"]}


def payment_vote(conn: psycopg.Connection, run_id: str, call_id: str, actor: str, approved: bool,
                 reason: str, practice: bool) -> str:
    """Apply the dbt-owned vote policy inside the caller's settlement transaction.

    Raises:
        RuntimeError: The vote was stale or the actor was ineligible.
        psycopg.Error: PostgreSQL could not serialize the vote.
    """
    stage = conn.execute(runtime_sql("payment_vote"),
                         (run_id, call_id, actor, approved, reason, practice)).fetchone()["stage"]
    if stage not in ("confirming", "final"):
        raise RuntimeError(f"Payment vote refused: {stage}")
    return stage


def reject_staged_reconciliation_test(run_id: str, reason: str, actor: str, call_id: str) -> bool:
    """Close a proposal without releasing its workbook or queueing a dashboard update.

    Raises:
        RuntimeError: Neon is unconfigured.
        psycopg.Error: The rejection could not be saved.
    """
    with connect() as conn, conn.transaction():
        payment_vote(conn, run_id, call_id, actor, False, reason, True)
        cursor = conn.execute(
            runtime_sql("reject_staged_reconciliation_test"),
            {"run_id": run_id, "reason": reason, "actor": actor},
        )
    return cursor.rowcount == 1


def finish_reconciliation_test(run_id: str, status: str, outcomes: list[dict[str, Any]], error_type: str = "",
                               *, invoice_inputs: list[dict[str, Any]] | None = None, report_path: str = "",
                               actor: str = "", reason: str = "", call_id: str = "") -> str:
    """Store test outcomes and finish the shared run in a single transaction.

    Raises:
        RuntimeError: Neon is unconfigured or the test is missing or already finished.
        psycopg.Error: The audit record could not be updated.
    """
    counts = {key: sum(item["outcome"] == key for item in outcomes)
              for key in ("matched", "review", "pending", "unidentified")}
    with connect() as conn, conn.transaction():
        if status == "completed":
            if payment_vote(conn, run_id, call_id, actor, True, reason, True) == "confirming":
                return "confirming"
        cursor = conn.execute(
            runtime_sql("finish_reconciliation_test"),
            {**counts, "status": "done" if status == "completed" else "failed", "test_status": status,
             "run_id": run_id, "error_type": error_type, "invoice_inputs": Jsonb(invoice_inputs, dumps=to_json),
             "actor": actor, "reason": reason,
             "ready": status == "completed" and bool(report_path), "report_path": report_path},
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Reconciliation test is missing or already finished.")
        _insert_matches(conn, run_id, file_reconciliation_matches(outcomes))
    return "final"


def file_reconciliation_matches(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert file-scoped outcomes to the shared run audit contract."""
    return [
        {**{key: item[key] for key in ("score", "invoice_number", "invoice_total", "payment_amount", "payment_reference") if key in item},
         "outcome": item["outcome"], "reasons": ", ".join(item.get("reasons") or []), "details": item}
        for item in outcomes
    ]


def start_batch(conn: psycopg.Connection, origin: str, product: str, label: str) -> str:
    """Open a batch (a pile of documents processed together) and return its id."""
    row = conn.execute(
        runtime_sql("start_batch"), (origin, product, label),
    ).fetchone()
    return str(row["id"])


def close_batch(conn: psycopg.Connection, batch_id: str, status: str) -> None:
    """Mark a batch processed or reconciled."""
    conn.execute(runtime_sql("close_batch"), (status, batch_id))


def close_stale_batches(conn: psycopg.Connection, minutes: int) -> int:
    """Close batches left open longer than `minutes` (a pass that was interrupted) and return how many."""
    cursor = conn.execute(
        runtime_sql("close_stale_batches"),
        (minutes,),
    )
    return cursor.rowcount or 0


def stalled_documents(conn: psycopg.Connection, minutes: int, limit: int) -> list[dict[str, Any]]:
    """Email attachments still pending after `minutes` that have a local copy to retry."""
    return conn.execute(
        runtime_sql("stalled_documents"),
        (minutes, limit),
    ).fetchall()


def extraction_fields(conn: psycopg.Connection, document_id: str) -> dict[str, Any]:
    """Key fields stored for a document's extraction ({} when it has none)."""
    row = conn.execute(
        runtime_sql("extraction_fields"), (document_id,),
    ).fetchone()
    return dict(row) if row else {}


def message_seen(conn: psycopg.Connection, message_id: str) -> bool:
    """True when a message with this Message-ID was already handled."""
    return conn.execute(runtime_sql("message_seen"), (message_id,)).fetchone() is not None


def record_message(conn: psycopg.Connection, data: dict[str, Any]) -> str:
    """Insert (or refresh) an inbound message and return its id."""
    row = conn.execute(
        runtime_sql("record_message"),
        {"reject_reason": None, "batch_id": None, "uid": "", "received_at": None, **data},
    ).fetchone()
    return str(row["id"])


def media_category(file_name: str, mime_type: str) -> str:
    """Kind of file (image, video, audio, pdf, office, spreadsheet, text) by extension, then MIME prefix; 'other' otherwise."""
    extension = Path(file_name).suffix.lower()
    for category, extensions in MEDIA_CATEGORIES.items():
        if extension in extensions:
            return category
    prefix = (mime_type or "").split("/", 1)[0].lower()
    return prefix if prefix in MEDIA_CATEGORIES else MEDIA_CATEGORY_OTHER


def upsert_document(conn: psycopg.Connection, data: dict[str, Any]) -> tuple[str, str]:
    """Insert a document by SHA-256 (or keep the existing one) and return (id, status before this call).

    A repeat of a known file only counts the arrival (times_received, last_received_at): it is never extracted twice."""
    existing = conn.execute(runtime_sql("find_document"), (data["sha256"],)).fetchone()
    if existing:
        conn.execute(
            runtime_sql("refresh_document"),
            (data.get("batch_id"), data.get("message_id"), data.get("local_path", ""), data.get("mime_type", ""), existing["id"]),
        )
        return str(existing["id"]), existing["status"]
    values = {"mime_type": "", "message_id": None, "batch_id": None, "local_path": "", "reject_reason": None, **data}
    values["file_extension"] = Path(values["file_name"]).suffix.lower()
    values["media_category"] = media_category(values["file_name"], values["mime_type"])
    row = conn.execute(
        runtime_sql("insert_document"),
        values,
    ).fetchone()
    return str(row["id"]), ""


def save_processing_stats(conn: psycopg.Connection, document_id: str, calls: list[dict[str, Any]], product: str = "autopilot") -> None:
    """Store one row per Ignite API / Gemini call made for a document (see `usage.record`)."""
    for call in calls:
        conn.execute(
            runtime_sql("save_processing_stats"),
            {"provider": "", "model": "", "status": "ok", "input_tokens": None, "output_tokens": None, "total_tokens": None,
             "service_duration_ms": None, "error": "", **call, "document_id": document_id, "product": product},
        )


def set_document_status(conn: psycopg.Connection, document_id: str, status: str, reason: str | None = None) -> None:
    """Move a document along its lifecycle."""
    conn.execute(
        runtime_sql("set_document_status"), (status, reason, document_id),
    )


def set_blob_metadata(conn: psycopg.Connection, document_id: str, container: str, blob_name: str, blob_url: str) -> None:
    """Record the raw Blob object reference and storage service metadata for one document."""
    conn.execute(
        runtime_sql("set_blob_metadata"),
        (container, blob_name, blob_url, Jsonb({"storage": {"provider": "azure_blob", "container": container, "blob_name": blob_name}}), document_id),
    )


def _clean_extraction_text(value: Any) -> Any:
    """Replace embedded NULs with spaces before sending extraction text to PostgreSQL."""
    if isinstance(value, str):
        return value.replace("\x00", " ")
    if isinstance(value, dict):
        return {_clean_extraction_text(key): _clean_extraction_text(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_extraction_text(item) for item in value]
    return value


def save_extraction(conn: psycopg.Connection, document_id: str, data: dict[str, Any]) -> None:
    """Insert or replace the extraction of a document (key fields, rows, insights)."""
    values = {
        "document_id": document_id, "ignite_extraction_id": None, "template": "", "doc_kind": "otro", "amount": None,
        "currency": "", "doc_date": None, "counterparty": "", "doc_number": "", "via": "", **data,
    }
    values = _clean_extraction_text(values)
    values["rows"] = Jsonb(values.get("rows") or [], dumps=to_json)
    values["insights"] = Jsonb(values.get("insights") or {}, dumps=to_json)
    conn.execute(
        runtime_sql("save_extraction"),
        values,
    )


def invoice_reprocess_source(conn: psycopg.Connection, source_id: str, document_id: str) -> dict[str, Any] | None:
    """Read the explicitly selected Ignite extraction to apply to an existing invoice."""
    return conn.execute(
        runtime_sql("invoice_reprocess_source"),
        (document_id, source_id),
    ).fetchone()


def overwrite_invoice_extraction(conn: psycopg.Connection, document_id: str, source_id: str, data: dict[str, Any]) -> str:
    """Replace one invoice extraction and retire its previous source ID atomically."""
    with conn.transaction():
        current = conn.execute(
            runtime_sql("lock_extraction"),
            {"source": source_id, "document": document_id, "revision": data.get("expected_revision"),
             "number": data["doc_number"], "issuer": data.get("counterparty", ""),
             "rows": Jsonb(data.get("rows") or [], dumps=to_json)},
        ).fetchone()
        if not current or not current["same_invoice"]:
            return "different_invoice"
        if current["source_id"] == source_id:
            return "already_current"
        if not current["unchanged"]:
            return "stale_revision"
        if current["retired"]:
            return "retired"
        if conn.execute(
            runtime_sql("check_extraction"),
            (source_id, source_id),
        ).fetchone():
            return "already_imported"
        save_extraction(conn, document_id, {**data, "ignite_extraction_id": source_id})
        if current["source_id"]:
            conn.execute(
                runtime_sql("replace_extraction"),
                (current["source_id"], document_id),
            )
    logger.info("Overwrote invoice extraction for document %s from Ignite source %s", document_id, source_id)
    return "replaced"


def link_pending_extractions(conn: psycopg.Connection) -> int:
    """Link mutual single candidates by template, size, extension and processing window."""
    has_ignite = conn.execute(runtime_sql("has_extractions")).fetchone()["ok"]
    if not has_ignite:
        return 0
    rows = conn.execute(
        runtime_sql("link_pending_extractions"),
        (LINK_WINDOW_MINUTES,),
    ).fetchall()
    return len(rows)


def external_extractions(conn: psycopg.Connection, limit: int) -> list[dict[str, Any]]:
    """Ignite API extractions no flow document points to (processed by Ignite Chat or another client), oldest first."""
    if not conn.execute(runtime_sql("has_extractions")).fetchone()["ok"]:
        return []
    return conn.execute(
        runtime_sql("external_extractions"),
        (LINK_WINDOW_MINUTES, ADOPT_DELAY_MINUTES, limit),
    ).fetchall()


@cache
def _runtime_views() -> dict[str, str]:
    """Read Neon view roles once per process using the bundled dbt schema naming convention.

    Raises:
        OSError: The bundled project or model properties cannot be read.
        yaml.YAMLError: A bundled dbt file contains invalid YAML.
        KeyError: A required project or model setting is missing.
        ValueError: A runtime role is duplicated or an identifier is unsafe.
    """
    root = APP_DIR / "dbt_objects"
    project = yaml.safe_load((root / "dbt_project.yml").read_text(encoding="utf-8"))
    target = project["models"][project["name"]]["conciliacion_pagos"]["neon"]
    properties = root / "models" / "conciliacion_pagos" / "neon" / "schema.yml"
    views = {}
    for model in yaml.safe_load(properties.read_text(encoding="utf-8"))["models"]:
        config = model.get("config", {})
        role = config.get("meta", {}).get("runtime_view")
        if role is None:
            continue
        schema = config.get("schema", target["+schema"])
        name = config.get("alias", model["name"])
        if role in views or not all(isinstance(part, str) and re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", part) for part in (role, schema, name)):
            raise ValueError(f"Invalid or duplicate dbt runtime view for {model['name']}")
        views[role] = f"{schema}.{name}"
    return views


@cache
def _runtime_rules() -> dict[str, str]:
    """Resolve the API and the legacy queue from the same properties used for publication.

    Raises:
        ValueError: A configured identifier is invalid or a role is ambiguous.
        KeyError: The required source or configuration is missing.
    """
    root = APP_DIR / "dbt_objects"
    objects = yaml.safe_load((root / "dbt_project.yml").read_text(encoding="utf-8"))["vars"]["reconciliation_objects"]
    properties = root / "models" / "conciliacion_pagos" / "neon" / "sources.yml"
    sources = yaml.safe_load(properties.read_text(encoding="utf-8"))["sources"]
    queue = objects["queue"]
    source, = (s for s in sources if s["name"] == queue["source"])
    table, = (t for t in source["tables"] if t["name"] == queue["table"])
    roles = {role: (objects["schema"], name) for role, name in objects["functions"].items()}
    if "queue" in roles:
        raise ValueError("Reserved reconciliation role")
    roles["queue"] = (source.get("schema", source["name"]), table.get("identifier", table["name"]))
    for role, (schema, name) in roles.items():
        if not all(isinstance(part, str) and re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", part) for part in (role, schema, name)):
            raise ValueError("Invalid reconciliation identifier")
    return {role: ".".join(parts) for role, parts in roles.items()}


def dbt_query(template: str) -> str:
    """Resolve trusted view and rule roles. Values remain psycopg parameters."""
    sql = re.sub(r"\{\{ runtime_view\(([a-z_]+)\) \}\}", lambda m: _runtime_views()[m[1]], template)
    return re.sub(r"\{\{ runtime_rule\(([a-z_]+)\) \}\}", lambda m: _runtime_rules()[m[1]], sql)


@cache
def _runtime_statements() -> dict[str, str]:
    """Load named statements from the packaged dbt project.

    Raises:
        OSError: A required SQL catalog cannot be read.
        ValueError: A statement is empty or duplicated.
    """
    statements = {}
    for catalog in ("flow_store.sql", "reconciliation_mirror.sql"):
        content = (FLOW_DBT_SQL_DIR / "runtime" / catalog).read_text(encoding="utf-8")
        sections = re.split(r"^-- name: ([a-z_][a-z0-9_]*)$", content, flags=re.MULTILINE)
        if sections[0].strip() or len(sections) < 3:
            raise ValueError(f"Invalid runtime SQL catalog: {catalog}")
        for key, statement in zip(sections[1::2], sections[2::2], strict=True):
            if key in statements or not statement.strip():
                raise ValueError(f"Invalid runtime statement: {key}")
            statements[key] = statement.strip()
    return statements


@cache
def runtime_sql(key: str) -> str:
    """Resolve only view markers, leaving PostgreSQL JSON literals and bound parameters intact."""
    return dbt_query(_runtime_statements()[key])


def purge_legacy_requests(conn: psycopg.Connection, hours: int, seconds: int) -> None:
    """Expire abandoned requests from older callers without waiting on active ones.

    Raises:
        psycopg.Error: The cleanup query failed.
    """
    conn.execute(runtime_sql("purge_legacy_requests"), (hours, seconds))


def evaluate_reconciliation(conn: psycopg.Connection, operation: str, payload: dict, settings: dict) -> list | None:
    """Evaluate with the deployed rules only if workbook settings and field bindings still match.

    Raises:
        psycopg.Error: The database could not run the versioned function.
    """
    return conn.execute(
        runtime_sql("evaluate_reconciliation"), (Jsonb(settings), operation, Jsonb(payload)),
    ).fetchone()["result"]


def invoice_reconciliation_scope(conn: psycopg.Connection, document_id: str) -> dict[str, Any] | None:
    """Resolve an invoice version to its current extraction and complete document lineage."""
    return conn.execute(
        runtime_sql("invoice_reconciliation_scope"),
        (document_id,),
    ).fetchone()


def invoice_corrections_enabled(conn: psycopg.Connection) -> bool:
    """Require active-only indexes and the explicit removal of the legacy indexes."""
    return bool(conn.execute(
        runtime_sql("invoice_corrections_enabled"),
    ).fetchone()["enabled"])


def reconcilable_documents(conn: psycopg.Connection, batch_id: str | None = None, *,
                           invoice_document_id: str | None = None,
                           invoice_document_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """Read extracted batch documents or one invoice and its possible payment counterparts."""
    return conn.execute(
        runtime_sql("reconcilable_documents"),
        {"kinds": list(PAYMENT_KINDS), "batch": batch_id, "invoice": invoice_document_id,
         "scope": invoice_document_ids or []},
    ).fetchall()


def matched_identities(conn: psycopg.Connection, invoices: list[str], payments: list[str], *,
                       invoice_document_ids: list[str] | None = None) -> tuple[set[str], set[str]]:
    """Return the matching candidates already confirmed by a completed run."""
    if not (invoices or payments):
        return set(), set()
    rows = conn.execute(
        runtime_sql("matched_identities"),
        (invoice_document_ids or [], invoices, payments),
    ).fetchall()
    return (
        {row["invoice_identity"] for row in rows if row["invoice_identity"]},
        {row["payment_identity"] for row in rows if row["payment_identity"]},
    )


def matched_file_hashes(conn: psycopg.Connection, sha256: list[str]) -> set[str]:
    """Find exact files settled before or after identity keys were introduced."""
    if not sha256:
        return set()
    rows = conn.execute(
        runtime_sql("matched_file_hashes"),
        (sha256,),
    ).fetchall()
    return {row["sha256"] for row in rows}


def pending_batch_id(conn: psycopg.Connection, preferred: str | None = None, *, ready_only: bool = False) -> str | None:
    """Return a requested batch or select ready work ahead of recoverable queued batches."""
    if preferred:
        requested = conn.execute(
            runtime_sql("requested_batch"),
            (preferred,),
        ).fetchone()
        return str(requested["id"]) if requested else None
    row = conn.execute(
        runtime_sql("next_batch"),
        {"ready": ready_only, "kinds": list(PAYMENT_KINDS)},
    ).fetchone()
    return str(row["id"]) if row else None


def incomplete_batch_documents(conn: psycopg.Connection, batch_id: str | None) -> list[dict[str, Any]]:
    """Return accepted documents in one batch whose extraction did not reach a terminal state."""
    if not batch_id:
        return []
    return conn.execute(
        runtime_sql("incomplete_batch_documents"),
        (batch_id,),
    ).fetchall()


def pending_blob_documents(conn: psycopg.Connection, batch_id: str | None = None) -> list[dict[str, Any]]:
    """Blob uploads in this batch that have not reached a terminal extraction state."""
    return conn.execute(
        runtime_sql("pending_blob_documents"),
        {"batch": batch_id},
    ).fetchall()


def register_source(conn: psycopg.Connection, kind: str, location: str, label: str, role: str = "payments") -> str:
    """Add (or re-enable) a reconciliation source owned by the user and return its id.

    `role` says what its rows are: 'payments' (bank movements, payment records) or 'invoices' (what the ERP says is owed).
    """
    row = conn.execute(
        runtime_sql("register_source"),
        (kind, location, label, role),
    ).fetchone()
    return str(row["id"])


def disable_source(conn: psycopg.Connection, location: str) -> bool:
    """Disable a registered reconciliation source without deleting its audit history."""
    row = conn.execute(
        runtime_sql("disable_source"),
        (location,),
    ).fetchone()
    return row is not None


def list_sources(conn: psycopg.Connection, enabled_only: bool = True) -> list[dict[str, Any]]:
    """Return the registered reconciliation sources."""
    return conn.execute(
        runtime_sql("list_sources"),
        (enabled_only,),
    ).fetchall()


def stage_manual(run: dict, matches: list[dict]) -> str:
    """Give a manual draft the same authoritative tray as scheduled reconciliation.

    Raises:
        RuntimeError: The shared database is unavailable.
        psycopg.Error: The proposal could not be staged.
    """
    with connect() as conn:
        ensure_schema(conn)
        return save_run(conn, run, [], matches)


def save_run(conn: psycopg.Connection, run: dict[str, Any], source_ids: list[str], matches: list[dict[str, Any]],
             completed_document_ids: list[str] | None = None) -> str:
    """Store a reconciliation run, the sources it used and every outcome row; returns the run id."""
    with conn.transaction():
        if run.get("owner_proposal"):
            if not run.get("batch_id"):
                run = {**run, "batch_id": start_batch(conn, "manual", "autopilot", "Manual reconciliation")}
            if not run.get("supersede_invoice_document_id"):
                conn.execute(runtime_sql("lock_batch"), (run["batch_id"],))
                if conn.execute(
                    runtime_sql("existing_proposal"), (run["batch_id"],),
                ).fetchone():
                    raise RuntimeError("This batch already has an owner proposal.")
            proposal = {**run["owner_proposal"], "batch_id": run["batch_id"], "matches": matches, "sources": source_ids,
                        "documents": completed_document_ids, "run": {k: v for k, v in run.items() if k != "owner_proposal"}}
            row = conn.execute(
                runtime_sql("stage_proposal"),
                (run.get("batch_id"), run["matched"], run["review"], run["pending"], run["unidentified"],
                 Jsonb(proposal, dumps=to_json), *_origin.get()),
            ).fetchone()
            run["owner_proposal"]["batch_id"] = run["batch_id"]
            return str(row["id"])
        return _insert_run(conn, run, source_ids, matches, completed_document_ids)


def decide_operational(conn: psycopg.Connection, run_id: str, call_id: str, approved: bool,
                       actor: str, reason: str, verify: Any) -> dict:
    """Claim one saved proposal, recheck its evidence and atomically apply the owner's choice.

    Raises:
        RuntimeError: The decision was already made or the supporting records changed.
        psycopg.Error: The transaction could not be committed.
    """
    with conn.transaction():
        row = conn.execute(
            runtime_sql("lock_proposal"), (run_id, call_id),
        ).fetchone()
        if not row:
            raise RuntimeError("No pending proposal")
        proposal = row["owner_proposal"]
        proposal.setdefault("started_at", row["started_at"].isoformat())
        run = proposal["run"]
        if payment_vote(conn, run_id, call_id, actor, approved, reason, False) == "confirming":
            return {**proposal, "confirming": True}
        if approved:
            run["report_path"] = verify(run["report_path"], proposal["artifact"])
            conn.execute(runtime_sql("lock_decision"))
            for document, revision in sorted(proposal.get("revisions", {}).items()):
                if revision:
                    current = conn.execute(
                        runtime_sql("current_revision"), (document,),
                    ).fetchone()
                    if not current or current["revision"] != revision:
                        raise RuntimeError("The document changed after review")
            matches = proposal["matches"]
            invoices = [m["invoice_identity"] for m in matches if m.get("invoice_identity")]
            payments = [m["payment_identity"] for m in matches if m.get("payment_identity")]
            excluded = run.get("invoice_document_ids") if run.get("supersede_invoice_document_id") else None
            if any(matched_identities(conn, invoices, payments, invoice_document_ids=excluded)):
                raise RuntimeError("A settlement was already confirmed")
            _apply_outcomes(conn, run_id, run, proposal["sources"], matches, proposal["documents"])
            if run.get("batch_id") and not run.get("supersede_invoice_document_id"):
                close_batch(conn, run["batch_id"], "reconciled")
        conn.execute(
            runtime_sql("record_decision"),
            ("done" if approved else "failed", approved, approved, run["report_path"] if approved else "",
             run["summary"] if approved else "", Jsonb(run.get("source_snapshots", {})),
             Jsonb(run.get("foundry_reviews", {}) if approved else {}), "approve" if approved else "reject",
             actor, reason, run_id),
        )
        return proposal


def _insert_run(conn: psycopg.Connection, run: dict[str, Any], source_ids: list[str], matches: list[dict[str, Any]],
                completed_document_ids: list[str] | None) -> str:
    """Insert the run and queue completed results in the same transaction."""
    row = conn.execute(
        runtime_sql("insert_run"),
        {"batch_id": None, "status": "done", "matched": 0, "review": 0, "pending": 0, "unidentified": 0, "report_path": "", "summary": "",
         "report_ready": bool(run.get("report_path")),
         **run, "start_mode": _origin.get()[0], "initiated_by": _origin.get()[1], "source_snapshots": Jsonb(run.get("source_snapshots", {})),
         "foundry_reviews": Jsonb(run.get("foundry_reviews", {}))},
    ).fetchone()
    run_id = str(row["id"])
    return _apply_outcomes(conn, run_id, run, source_ids, matches, completed_document_ids)


def _apply_outcomes(conn: psycopg.Connection, run_id: str, run: dict, source_ids: list[str],
                    matches: list[dict], completed_document_ids: list[str] | None) -> str:
    """Apply supersession checks, source links and confirmed outcomes in the caller's transaction."""
    invoice_document_id = run.get("supersede_invoice_document_id")
    if invoice_document_id and run.get("status") == "done":
        if not any(match.get("invoice_document_id") == invoice_document_id for match in matches):
            raise RuntimeError("An invoice correction must include a replacement outcome for that document.")
        expected_revision = run.get("invoice_revision")
        current = conn.execute(
            runtime_sql("apply_outcomes_current_revision"),
            (invoice_document_id,),
        ).fetchone()
        if not expected_revision or not current or current["revision"] != expected_revision:
            raise RuntimeError("The invoice extraction changed during reconciliation. Retry against the current version.")
        scope = invoice_reconciliation_scope(conn, invoice_document_id)
        if not scope or str(scope["document_id"]) != invoice_document_id:
            raise RuntimeError("A new invoice version became current during reconciliation. Retry the correction.")
        conn.execute(
            runtime_sql("supersede_matches"),
            (run_id, run.get("invoice_document_ids") or [invoice_document_id]),
        )
    for source_id in source_ids:
        conn.execute(runtime_sql("link_source"), (run_id, source_id))
    _insert_matches(conn, run_id, matches)
    if run.get("status", "done") == "done" and completed_document_ids:
        conn.execute(runtime_sql("complete_documents"),
                     (completed_document_ids,))
    return run_id


def _insert_matches(conn: psycopg.Connection, run_id: str, matches: list[dict[str, Any]]) -> None:
    """Write outcome rows for a reconciliation run."""
    for match in matches:
        conn.execute(
            runtime_sql("insert_matches"),
            {"invoice_document_id": None, "invoice_source_id": None, "payment_document_id": None, "payment_source_id": None, "score": 0,
             "invoice_number": "", "invoice_total": None, "payment_amount": None, "payment_reference": "", "reasons": "",
             "invoice_identity": None, "payment_identity": None, **match, "run_id": run_id, "details": Jsonb(match.get("details", {}), dumps=to_json)},
        )

def save_foundry_recommendations(conn: psycopg.Connection, recommendations: dict[str, dict[str, Any]]) -> int:
    """Persist advisory-only Foundry results on their invoice extractions; returns affected rows."""
    updated = 0
    for document_id, payload in recommendations.items():
        cursor = conn.execute(
            runtime_sql("save_foundry_recommendations"),
            (Jsonb(payload), str(payload.get("status") or "error"), str(payload.get("agent") or ""), document_id),
        )
        updated += cursor.rowcount
    return updated


def save_service_resource(conn: psycopg.Connection, resource: dict[str, Any]) -> None:
    """Upsert safe metadata for one external service in the shared Neon inventory."""
    conn.execute(
        runtime_sql("save_service_resource"),
        {**resource, "configuration": Jsonb(resource.get("configuration") or {})},
    )


def load_mailbox_state(conn: psycopg.Connection, mailbox: str) -> dict[str, Any]:
    """Where the payment inbox stopped reading (`uidvalidity`, `last_uid`); {} before the first pass of any node."""
    row = conn.execute(runtime_sql("load_mailbox_state"), (mailbox,)).fetchone()
    return {"uidvalidity": row["uidvalidity"], "last_uid": int(row["last_uid"])} if row else {}


def save_mailbox_state(conn: psycopg.Connection, mailbox: str, state: dict[str, Any]) -> None:
    """Store where the payment inbox stopped reading, shared by the desktop and the cloud node."""
    if "last_uid" not in state:
        return
    conn.execute(
        runtime_sql("save_mailbox_state"),
        (mailbox, str(state.get("uidvalidity") or ""), int(state["last_uid"])),
    )


def acquire_lease(conn: psycopg.Connection, name: str, holder: str, seconds: int) -> bool:
    """Take the named lease for `seconds` when it is free, expired or already ours (one statement, safe behind Neon's pooler)."""
    row = conn.execute(
        runtime_sql("acquire_lease"),
        {"name": name, "holder": holder, "secs": seconds},
    ).fetchone()
    return row is not None


def lease_holder(conn: psycopg.Connection, name: str) -> str:
    """Who holds an unexpired lease ('' when it is free)."""
    row = conn.execute(runtime_sql("lease_holder"), (name,)).fetchone()
    return row["holder"] if row else ""


def release_lease(conn: psycopg.Connection, name: str, holder: str) -> None:
    """Give the lease back (only when we still hold it)."""
    conn.execute(runtime_sql("release_lease"), (name, holder))


def needs_reconciliation(conn: psycopg.Connection) -> bool:
    """True when an extracted payment document belongs to a batch that can be evaluated."""
    row = conn.execute(
        runtime_sql("needs_reconciliation"),
        (list(PAYMENT_KINDS),),
    ).fetchone()
    return bool(row["pending"])


def cached_invoice(sha256: str) -> dict[str, Any] | None:
    """Read cached invoice rows and their identifiers together by source byte hash.

    Raises:
        psycopg.Error: The Neon lookup failed.
        RuntimeError: No Neon connection is configured.
    """
    with connect(read_only=True) as conn:
        row = conn.execute(
            runtime_sql("cached_document"),
            (sha256,),
        ).fetchone()
        if row and row["rows"]:
            return {**row, "source": "shared_flow_cache"}
        available = conn.execute(runtime_sql("has_test_cache")).fetchone()
        if not available["present"]:
            return None
        fixture = conn.execute(
            runtime_sql("cached_extraction"),
            (sha256,),
        ).fetchone()
    if not fixture:
        return None
    return {"rows": normalize_rows(fixture["extracted_info"]), "source": "test_fixture_cache",
            "ignite_extraction_id": fixture["ignite_extraction_id"]}


def find_flow_invoice(conn: psycopg.Connection, invoice_number: str) -> list[dict[str, Any]]:
    """Find current flow invoice identifiers, returning distinct candidates for review.

    Raises:
        psycopg.Error: The Neon lookup failed.
    """
    return conn.execute(
        runtime_sql("find_flow_invoice"),
        (invoice_number,),
    ).fetchall()


def reconciliation_history(conn: psycopg.Connection, reconciliation_id: str | None, limit: int,
                           pending_only: bool = False) -> list[dict[str, Any]]:
    """Read persisted counts, report readiness, and Azure queue state for Autopilot runs.

    Raises:
        psycopg.Error: The Neon history query failed.
    """
    return conn.execute(
        runtime_sql("reconciliation_history"),
        (reconciliation_id, reconciliation_id, reconciliation_id, pending_only, limit),
    ).fetchall()


def reconciliation_reviews(conn: psycopg.Connection, run_id: str) -> dict[str, Any] | None:
    """Read saved human review cases for one completed operational reconciliation.

    Raises:
        psycopg.Error: Neon could not read the review cases.
    """
    row = conn.execute(
        runtime_sql("reconciliation_reviews"),
        (run_id,),
    ).fetchone()
    return row["foundry_reviews"] if row else None


def record_review_decision(conn: psycopg.Connection, run_id: str, case_id: str, decision: str, reason: str,
                           actor: str = "desktop") -> str | None:
    """Write one human decision per case and return the original process start on success.

    Raises:
        psycopg.Error: Neon could not record the decision.
    """
    row = conn.execute(
        runtime_sql("record_review_decision"),
        (case_id, decision, reason, actor, run_id, case_id, case_id),
    ).fetchone()
    return row["process_start"].isoformat() if row else None


def advisory_history(conn: psycopg.Connection, keys: list[dict[str, Any]], per_case: int) -> list[dict[str, Any]]:
    """Read bounded prior outcomes for exact invoice documents or exact payment identities.

    Raises:
        psycopg.Error: Neon could not read the history.
    """
    return conn.execute(
        runtime_sql("advisory_history"),
        (Jsonb(keys), per_case),
    ).fetchall()


def batch_summaries(conn: psycopg.Connection, limit: int = 5) -> list[dict[str, Any]]:
    """Newest batches with document counts and reject reasons."""
    batches = conn.execute(runtime_sql("batch_summaries"), (limit,)).fetchall()
    for batch in batches:
        batch["reasons"] = {
            row["reject_reason"]: row["n"]
            for row in conn.execute(
                runtime_sql("batch_rejections"),
                {"b": batch["id"]},
            ).fetchall()
        }
    return batches


def search_ignite_chunks(conn: psycopg.Connection, query_vector: str, limit: int) -> list[dict[str, Any]]:
    """Nearest Ignite API RAG chunks to a query embedding (cosine), with their extraction."""
    if not conn.execute(runtime_sql("search_ignite_chunks_has_extractions")).fetchone()["ok"]:
        return []
    return conn.execute(
        runtime_sql("search_ignite_chunks"),
        (query_vector, query_vector, limit),
    ).fetchall()


def json_default(value: Any) -> Any:
    """JSON encoder for dates and decimals in tool output."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def to_json(value: Any) -> str:
    """Compact JSON for tool output."""
    return json.dumps(value, ensure_ascii=False, default=json_default)
