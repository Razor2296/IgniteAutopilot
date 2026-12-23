"""Shared Neon schema `ignite_flow`: the payment-documents flow across Ignite API, Ignite Chat and Autopilot.

Relations (integrity enforced with foreign keys):

    batches ──< inbound_messages ──< documents ──< extractions >── ignite.extractions (Ignite API RAG)
    reconciliation_sources ──< reconciliation_runs >── batches
    reconciliation_runs ──< reconciliation_matches >── documents (invoice side and payment side)

Each product writes rows with its own `product` (autopilot | chat | api). Documents are unique by
SHA-256, so the same file arriving by email, through Ignite Chat or dropped in a folder is one row.
`ignite.extractions` belongs to Ignite API; rows here point to it (`on delete set null`) and the
link is filled as soon as Ignite API's asynchronous persistence has written the extraction.
All functions are synchronous (psycopg); callers run them in a thread.
"""

import json
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from backend.core.ignite_rows import normalize_rows
from backend.core.module_config import module_value
from backend.core.paths import APP_DIR
from backend.core.settings import database_url

logger = logging.getLogger(__name__)

SEARCH_PATH = "ignite_flow,ignite,public,extensions"
"""Schemas visible to the flow queries (pgvector lives in `extensions`)."""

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
    conn.execute("select set_config('search_path', %s, false)", (SEARCH_PATH,))
    if read_only:
        conn.execute("set default_transaction_read_only = on")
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
            """insert into ignite_flow.reconciliation_runs (id, product, status, es_prueba, summary, report_ready, start_mode, initiated_by)
               values (%s, 'autopilot', 'waiting', true, %s, false, %s, %s) on conflict (id) do nothing""",
            (run_id, to_json({"test_label": label, "payment_sources": payment_sources, "input_fingerprint": fingerprint}), *_origin.get()),
        )
        row = conn.execute(
            """select started_at, status, matched, review, pending, unidentified, report_ready,
                      summary::jsonb->>'input_fingerprint' as fingerprint,
                      summary::jsonb->>'owner_decision' as owner_decision,
                      coalesce(summary::jsonb->>'approval_call', id::text) as approval_call,
                      coalesce(summary::jsonb->>'awaiting_owner', '') as awaiting_owner
               from ignite_flow.reconciliation_runs where id = %s and es_prueba for update""",
            (run_id,),
        ).fetchone()
        if not row or row["fingerprint"] != fingerprint:
            raise RuntimeError("The run ID already belongs to a different reconciliation request.")
        if row["status"] == "failed" and row.get("owner_decision") != "reject":
            conn.execute("update ignite_flow.reconciliation_runs set status = 'waiting', finished_at = null where id = %s", (run_id,))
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
            """update ignite_flow.reconciliation_runs
               set matched = %(matched)s, review = %(review)s, pending = %(pending)s, unidentified = %(unidentified)s,
                   report_ready = false, azure_mirror_pending = false,
                   summary = (summary::jsonb || jsonb_build_object(
                       'awaiting_owner', true, 'report_path', %(report_path)s::text,
                       'approval_call', gen_random_uuid(), 'artifact', %(artifact)s::jsonb,
                       'invoice_inputs', %(invoice_inputs)s::jsonb, 'outcomes', %(outcomes)s::jsonb))::text
               where id = %(run_id)s and product = 'autopilot' and es_prueba and status = 'waiting'
                 and coalesce(summary::jsonb->>'awaiting_owner', '') <> 'true'
               returning summary::jsonb->>'approval_call' as approval_call""",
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
            """select started_at, summary::jsonb as summary from ignite_flow.reconciliation_runs
               where id = %s and product = 'autopilot' and es_prueba and status = 'waiting'
                 and coalesce(summary::jsonb->>'awaiting_owner', '') = 'true'""",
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
    stage = conn.execute("select ignite_flow.cast_payment_vote(%s, %s, %s, %s, %s, %s) as stage",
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
            """update ignite_flow.reconciliation_runs
               set status = 'failed', finished_at = now(), report_ready = false, azure_mirror_pending = false,
                   summary = (summary::jsonb || jsonb_build_object(
                       'awaiting_owner', false, 'owner_decision', 'reject', 'owner_reason', %(reason)s::text,
                       'owner_actor', %(actor)s::text, 'decided_at', now()))::text
               where id = %(run_id)s and product = 'autopilot' and es_prueba and status = 'waiting'
                 and coalesce(summary::jsonb->>'awaiting_owner', '') = 'true'""",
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
            """update ignite_flow.reconciliation_runs set status = %(status)s, finished_at = now(),
                   matched = %(matched)s, review = %(review)s, pending = %(pending)s, unidentified = %(unidentified)s,
                   azure_mirror_pending = %(ready)s, report_ready = %(ready)s, report_path = %(report_path)s,
                   summary = (summary::jsonb || jsonb_build_object('test_status', %(test_status)s::text,
                       'awaiting_owner', false, 'error_type', nullif(%(error_type)s, ''),
                       'invoice_inputs', %(invoice_inputs)s::jsonb) ||
                       case when %(actor)s::text <> '' then jsonb_build_object(
                           'owner_decision', 'approve', 'owner_actor', %(actor)s::text,
                           'owner_reason', %(reason)s::text, 'decided_at', now()) else '{}'::jsonb end)::text
               where id = %(run_id)s and product = 'autopilot' and es_prueba and status = 'waiting'
                 and (coalesce(summary::jsonb->>'awaiting_owner', '') = 'true') = (%(actor)s::text <> '')""",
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
        "insert into ignite_flow.batches (origin, product, label) values (%s, %s, %s) returning id", (origin, product, label),
    ).fetchone()
    return str(row["id"])


def close_batch(conn: psycopg.Connection, batch_id: str, status: str) -> None:
    """Mark a batch processed or reconciled."""
    conn.execute("update ignite_flow.batches set status = %s, closed_at = now() where id = %s", (status, batch_id))


def close_stale_batches(conn: psycopg.Connection, minutes: int) -> int:
    """Close batches left open longer than `minutes` (a pass that was interrupted) and return how many."""
    cursor = conn.execute(
        "update ignite_flow.batches set status = 'processed', closed_at = now() where status = 'open' and created_at < now() - make_interval(mins => %s)",
        (minutes,),
    )
    return cursor.rowcount or 0


def stalled_documents(conn: psycopg.Connection, minutes: int, limit: int) -> list[dict[str, Any]]:
    """Email attachments still pending after `minutes` that have a local copy to retry."""
    return conn.execute(
        """select id, file_name, local_path, sha256, mime_type from ignite_flow.documents
           where status in ('received', 'failed') and origin = 'email' and blob_name = '' and local_path <> ''
             and updated_at < now() - make_interval(mins => %s)
           order by created_at limit %s""",
        (minutes, limit),
    ).fetchall()


def extraction_fields(conn: psycopg.Connection, document_id: str) -> dict[str, Any]:
    """Key fields stored for a document's extraction ({} when it has none)."""
    row = conn.execute(
        "select doc_kind, doc_number, doc_date, amount, currency, counterparty from ignite_flow.extractions where document_id = %s", (document_id,),
    ).fetchone()
    return dict(row) if row else {}


def message_seen(conn: psycopg.Connection, message_id: str) -> bool:
    """True when a message with this Message-ID was already handled."""
    return conn.execute("select 1 from ignite_flow.inbound_messages where message_id = %s", (message_id,)).fetchone() is not None


def record_message(conn: psycopg.Connection, data: dict[str, Any]) -> str:
    """Insert (or refresh) an inbound message and return its id."""
    row = conn.execute(
        """insert into ignite_flow.inbound_messages
               (message_id, mailbox, uid, sender, subject, received_at, status, reject_reason, batch_id)
           values (%(message_id)s, %(mailbox)s, %(uid)s, %(sender)s, %(subject)s, %(received_at)s, %(status)s, %(reject_reason)s, %(batch_id)s)
           on conflict (message_id) do update set status = excluded.status, reject_reason = excluded.reject_reason,
               batch_id = coalesce(ignite_flow.inbound_messages.batch_id, excluded.batch_id)
           returning id""",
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
    existing = conn.execute("select id, status from ignite_flow.documents where sha256 = %s", (data["sha256"],)).fetchone()
    if existing:
        conn.execute(
            """update ignite_flow.documents set batch_id = coalesce(batch_id, %s), message_id = coalesce(message_id, %s),
                   local_path = coalesce(nullif(%s, ''), local_path), mime_type = coalesce(nullif(%s, ''), mime_type),
                   times_received = times_received + 1, last_received_at = now(), updated_at = now() where id = %s""",
            (data.get("batch_id"), data.get("message_id"), data.get("local_path", ""), data.get("mime_type", ""), existing["id"]),
        )
        return str(existing["id"]), existing["status"]
    values = {"mime_type": "", "message_id": None, "batch_id": None, "local_path": "", "reject_reason": None, **data}
    values["file_extension"] = Path(values["file_name"]).suffix.lower()
    values["media_category"] = media_category(values["file_name"], values["mime_type"])
    row = conn.execute(
        """insert into ignite_flow.documents
               (sha256, file_name, mime_type, size_bytes, origin, product, message_id, batch_id, local_path, status, reject_reason,
                file_extension, media_category)
           values (%(sha256)s, %(file_name)s, %(mime_type)s, %(size_bytes)s, %(origin)s, %(product)s, %(message_id)s, %(batch_id)s,
                   %(local_path)s, %(status)s, %(reject_reason)s, %(file_extension)s, %(media_category)s)
           returning id""",
        values,
    ).fetchone()
    return str(row["id"]), ""


def save_processing_stats(conn: psycopg.Connection, document_id: str, calls: list[dict[str, Any]], product: str = "autopilot") -> None:
    """Store one row per Ignite API / Gemini call made for a document (see `usage.record`)."""
    for call in calls:
        conn.execute(
            """insert into ignite_flow.processing_stats
                   (document_id, product, step, service, provider, model, status, input_tokens, output_tokens, total_tokens,
                    duration_ms, service_duration_ms, error)
               values (%(document_id)s, %(product)s, %(step)s, %(service)s, %(provider)s, %(model)s, %(status)s, %(input_tokens)s,
                       %(output_tokens)s, %(total_tokens)s, %(duration_ms)s, %(service_duration_ms)s, %(error)s)""",
            {"provider": "", "model": "", "status": "ok", "input_tokens": None, "output_tokens": None, "total_tokens": None,
             "service_duration_ms": None, "error": "", **call, "document_id": document_id, "product": product},
        )


def set_document_status(conn: psycopg.Connection, document_id: str, status: str, reason: str | None = None) -> None:
    """Move a document along its lifecycle."""
    conn.execute(
        "update ignite_flow.documents set status = %s, reject_reason = %s, updated_at = now() where id = %s", (status, reason, document_id),
    )


def set_blob_metadata(conn: psycopg.Connection, document_id: str, container: str, blob_name: str, blob_url: str) -> None:
    """Record the raw Blob object reference and storage service metadata for one document."""
    conn.execute(
        """update ignite_flow.documents set blob_container=%s, blob_name=%s, blob_url=%s,
             service_metadata = service_metadata || %s, updated_at=now() where id=%s""",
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
        """insert into ignite_flow.extractions
               (document_id, ignite_extraction_id, template, doc_kind, amount, currency, doc_date, counterparty, doc_number, via, rows, insights)
           values (%(document_id)s, %(ignite_extraction_id)s, %(template)s, %(doc_kind)s, %(amount)s, %(currency)s, %(doc_date)s,
                   %(counterparty)s, %(doc_number)s, %(via)s, %(rows)s, %(insights)s)
           on conflict (document_id) do update set
               ignite_extraction_id = coalesce(excluded.ignite_extraction_id, ignite_flow.extractions.ignite_extraction_id),
               template = excluded.template, doc_kind = excluded.doc_kind, amount = excluded.amount, currency = excluded.currency,
               doc_date = excluded.doc_date, counterparty = excluded.counterparty, doc_number = excluded.doc_number,
               via = excluded.via, rows = excluded.rows, insights = excluded.insights""",
        values,
    )


def invoice_reprocess_source(conn: psycopg.Connection, source_id: str) -> dict[str, Any] | None:
    """Read the explicitly selected Ignite extraction to apply to an existing invoice."""
    return conn.execute(
        "select template_used, extracted_info from ignite.extractions where id = %s",
        (source_id,),
    ).fetchone()


def overwrite_invoice_extraction(conn: psycopg.Connection, document_id: str, source_id: str, data: dict[str, Any]) -> str:
    """Replace one invoice extraction and retire its previous source ID atomically."""
    with conn.transaction():
        current = conn.execute(
            """select ignite_extraction_id::text as source_id, doc_number,
                      %s::uuid = any(superseded_ignite_ids) as retired
               from ignite_flow.extractions where document_id = %s and doc_kind = 'factura' for update""",
            (source_id, document_id),
        ).fetchone()
        if not current or current["doc_number"].strip().casefold() != data["doc_number"].strip().casefold():
            return "different_invoice"
        if current["source_id"] == source_id:
            return "already_current"
        if current["retired"]:
            return "retired"
        if conn.execute(
            """select 1 from ignite_flow.extractions
               where ignite_extraction_id = %s or %s::uuid = any(superseded_ignite_ids)""",
            (source_id, source_id),
        ).fetchone():
            return "already_imported"
        save_extraction(conn, document_id, {**data, "ignite_extraction_id": source_id})
        if current["source_id"]:
            conn.execute(
                """update ignite_flow.extractions
                   set superseded_ignite_ids = array_append(superseded_ignite_ids, %s::uuid)
                   where document_id = %s""",
                (current["source_id"], document_id),
            )
    logger.info("Overwrote invoice extraction for document %s from Ignite source %s", document_id, source_id)
    return "replaced"


def link_pending_extractions(conn: psycopg.Connection) -> int:
    """Point flow extractions at the Ignite API extraction of the same file (name and size); returns how many were linked."""
    has_ignite = conn.execute("select to_regclass('ignite.extractions') is not null as ok").fetchone()["ok"]
    if not has_ignite:
        return 0
    rows = conn.execute(
        """update ignite_flow.extractions x set ignite_extraction_id = match.id
            from (
                select distinct on (fx.id) fx.id as flow_id, ie.id
                from ignite_flow.extractions fx
                join ignite_flow.documents d on d.id = fx.document_id
                join ignite.extractions ie on ie.file_size_bytes = d.size_bytes and ie.template_used = fx.template
                     and lower(substring(ie.file_name from '\\.[^.]+$')) = lower(substring(d.file_name from '\\.[^.]+$'))
                     and ie.created_at between d.created_at - interval '5 minutes' and d.created_at + interval '1 minute' * %s
                where fx.ignite_extraction_id is null and fx.template <> ''
                  and not exists (select 1 from ignite_flow.extractions taken
                                  where taken.ignite_extraction_id = ie.id or ie.id = any(taken.superseded_ignite_ids))
                order by fx.id, ie.created_at asc
            ) match
            where x.id = match.flow_id
            returning x.id""",
        (LINK_WINDOW_MINUTES,),
    ).fetchall()
    return len(rows)


def external_extractions(conn: psycopg.Connection, limit: int) -> list[dict[str, Any]]:
    """Ignite API extractions no flow document points to (processed by Ignite Chat or another client), oldest first."""
    if not conn.execute("select to_regclass('ignite.extractions') is not null as ok").fetchone()["ok"]:
        return []
    return conn.execute(
        """select ie.id, ie.created_at, ie.template_used, ie.file_name, ie.file_type, ie.file_size_bytes, ie.extracted_info,
                  ie.llm_provider, ie.model_used, ie.duration_seconds, ie.prompt_tokens, ie.completion_tokens, ie.total_tokens
           from ignite.extractions ie
           where not exists (select 1 from ignite_flow.extractions fx
                             where fx.ignite_extraction_id = ie.id or ie.id = any(fx.superseded_ignite_ids))
             and ie.created_at < now() - interval '1 minute' * %s
           order by ie.created_at asc limit %s""",
        (ADOPT_DELAY_MINUTES, limit),
    ).fetchall()


def invoice_reconciliation_scope(conn: psycopg.Connection, document_id: str) -> dict[str, Any] | None:
    """Resolve an invoice version to its current extraction and complete document lineage."""
    return conn.execute(
        """select active.documento_version_id as document_id, d.batch_id,
                  (select array_agg(s.documento_version_id) from rpt_conciliacion.int_flow_factura_versiones s
                   where s.documento_original_id = active.documento_original_id) as document_ids
           from rpt_conciliacion.int_flow_factura_versiones requested
           join rpt_conciliacion.int_flow_factura_versiones active using (documento_original_id)
           join ignite_flow.documents d on d.id = active.documento_version_id
           where requested.documento_version_id = %s and active.es_version_vigente""",
        (document_id,),
    ).fetchone()


def invoice_corrections_enabled(conn: psycopg.Connection) -> bool:
    """Require active-only indexes and the explicit removal of the legacy indexes."""
    return bool(conn.execute(
        """select to_regclass('ignite_flow.active_matches_invoice_identity_uidx') is not null
              and to_regclass('ignite_flow.active_matches_payment_identity_uidx') is not null
              and to_regclass('ignite_flow.matches_invoice_identity_uidx') is null
              and to_regclass('ignite_flow.matches_payment_identity_uidx') is null as enabled""",
    ).fetchone()["enabled"])


def reconcilable_documents(conn: psycopg.Connection, batch_id: str | None = None, *,
                           invoice_document_id: str | None = None,
                           invoice_document_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """Read extracted batch documents or one invoice and its possible payment counterparts."""
    return conn.execute(
        """select d.id, d.sha256, d.file_name, d.local_path, d.batch_id, x.doc_kind, x.rows, x.template,
                  (select created_at from ignite_flow.batches where id=d.batch_id) as batch_created_at,
                  md5(jsonb_build_array(x.ignite_extraction_id, x.rows)::text) as extraction_revision,
                  exists (
                      select 1 from ignite_flow.reconciliation_matches m
                      join ignite_flow.reconciliation_runs r on r.id = m.run_id
                      where r.status = 'done' and m.outcome = 'matched' and not r.es_prueba
                        and m.superseded_by_run_id is null
                        and (m.invoice_document_id is null or not (m.invoice_document_id = any(%(scope)s::uuid[])))
                        and (m.invoice_document_id = d.id
                             or (x.doc_kind = 'comprobante_pago' and m.payment_document_id = d.id
                                 and jsonb_array_length(x.rows) = 1))
                  ) as already_matched
           from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
           where x.doc_kind = any(%(kinds)s)
             and (
                (%(invoice)s::uuid is null and ((%(batch)s::uuid is null and d.status = 'extracted')
                    or (d.batch_id = %(batch)s::uuid and d.status in ('extracted', 'reconciled'))))
                or (%(invoice)s::uuid is not null and d.status in ('extracted', 'reconciled') and (
                    (d.id = %(invoice)s::uuid and x.doc_kind = 'factura')
                    or (x.doc_kind <> 'factura' and (
                        d.batch_id = (select batch_id from ignite_flow.documents where id = %(invoice)s::uuid)
                        or exists (select 1 from ignite_flow.reconciliation_matches prior
                            join ignite_flow.reconciliation_runs prior_run on prior_run.id = prior.run_id
                            where prior.invoice_document_id = any(%(scope)s::uuid[]) and prior.payment_document_id = d.id
                              and prior_run.status = 'done' and not prior_run.es_prueba)
                    ))
                ))
             )
           order by d.created_at""",
        {"kinds": list(PAYMENT_KINDS), "batch": batch_id, "invoice": invoice_document_id,
         "scope": invoice_document_ids or []},
    ).fetchall()


def matched_identities(conn: psycopg.Connection, invoices: list[str], payments: list[str], *,
                       invoice_document_ids: list[str] | None = None) -> tuple[set[str], set[str]]:
    """Return the matching candidates already confirmed by a completed run."""
    if not (invoices or payments):
        return set(), set()
    rows = conn.execute(
        """select m.invoice_identity, m.payment_identity
             from ignite_flow.reconciliation_matches m
             join ignite_flow.reconciliation_runs r on r.id = m.run_id
            where m.outcome = 'matched' and r.status = 'done' and not r.es_prueba
              and m.superseded_by_run_id is null
              and (m.invoice_document_id is null or not (m.invoice_document_id = any(%s::uuid[])))
              and ((m.invoice_identity is not null and m.invoice_identity = any(%s))
                or (m.payment_identity is not null and m.payment_identity = any(%s)))""",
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
        """select distinct d.sha256
             from ignite_flow.documents d
             join ignite_flow.reconciliation_matches m on m.invoice_document_id = d.id or m.payment_document_id = d.id
             join ignite_flow.reconciliation_runs r on r.id = m.run_id
             join ignite_flow.extractions x on x.document_id = d.id
            where d.sha256 = any(%s) and m.outcome = 'matched' and r.status = 'done' and not r.es_prueba
              and m.superseded_by_run_id is null
              and (m.invoice_document_id = d.id
                   or (x.doc_kind = 'comprobante_pago' and jsonb_array_length(x.rows) = 1))""",
        (sha256,),
    ).fetchall()
    return {row["sha256"] for row in rows}


def pending_batch_id(conn: psycopg.Connection, preferred: str | None = None, *, ready_only: bool = False) -> str | None:
    """Return a requested batch or select ready work ahead of recoverable queued batches."""
    if preferred:
        requested = conn.execute(
            """select b.id from ignite_flow.batches b where b.id = %s
               and not exists (select 1 from ignite_flow.reconciliation_runs r where r.batch_id=b.id
                               and r.product='autopilot' and r.owner_proposal is not null)
               and exists (select 1 from ignite_flow.documents d where d.batch_id=b.id
                           and d.status in ('received', 'failed', 'extracted'))""",
            (preferred,),
        ).fetchone()
        return str(requested["id"]) if requested else None
    row = conn.execute(
        """select b.id from ignite_flow.batches b
           where not exists (select 1 from ignite_flow.reconciliation_runs r where r.batch_id=b.id
                             and r.product='autopilot' and r.owner_proposal is not null)
             and ((not %(ready)s and exists (select 1 from ignite_flow.documents d where d.batch_id=b.id
                         and d.status in ('received', 'failed', 'extracted')))
               or (%(ready)s and exists (select 1 from ignite_flow.documents d
                    join ignite_flow.extractions x on x.document_id = d.id
                    where d.batch_id=b.id and d.status='extracted' and x.doc_kind=any(%(kinds)s))
                 and not exists (select 1 from ignite_flow.documents d where d.batch_id=b.id and d.status in ('received', 'failed'))))
             and not exists (
                 select 1 from ignite_flow.documents d
                 join lateral (
                     select status from ignite_flow.event_deliveries e where e.document_id = d.id
                     order by e.received_at desc limit 1
                 ) delivery on delivery.status = 'dead_lettered'
                 where d.batch_id = b.id and d.status in ('received', 'failed')
             )
           order by exists (
               select 1 from ignite_flow.documents d where d.batch_id = b.id and d.status in ('received', 'failed')
           ), b.created_at limit 1""",
        {"ready": ready_only, "kinds": list(PAYMENT_KINDS)},
    ).fetchone()
    return str(row["id"]) if row else None


def incomplete_batch_documents(conn: psycopg.Connection, batch_id: str | None) -> list[dict[str, Any]]:
    """Return accepted documents in one batch whose extraction did not reach a terminal state."""
    if not batch_id:
        return []
    return conn.execute(
        """select id, file_name, status from ignite_flow.documents
           where batch_id = %s and status in ('received', 'failed') order by created_at""",
        (batch_id,),
    ).fetchall()


def pending_blob_documents(conn: psycopg.Connection, batch_id: str | None = None) -> list[dict[str, Any]]:
    """Blob uploads in this batch that have not reached a terminal extraction state."""
    return conn.execute(
        """select d.id, d.file_name, d.status,
                  (select e.status from ignite_flow.event_deliveries e where e.document_id=d.id order by e.received_at desc limit 1) as event_status
           from ignite_flow.documents d
           where d.blob_name <> '' and d.status in ('received', 'failed')
             and (%(batch)s::uuid is null or d.batch_id = %(batch)s::uuid)
           order by d.created_at""",
        {"batch": batch_id},
    ).fetchall()


def register_source(conn: psycopg.Connection, kind: str, location: str, label: str, role: str = "payments") -> str:
    """Add (or re-enable) a reconciliation source owned by the user and return its id.

    `role` says what its rows are: 'payments' (bank movements, payment records) or 'invoices' (what the ERP says is owed).
    """
    row = conn.execute(
        """insert into ignite_flow.reconciliation_sources (kind, location, label, role) values (%s, %s, %s, %s)
           on conflict (location) do update set kind = excluded.kind, label = excluded.label, role = excluded.role, enabled = true
           returning id""",
        (kind, location, label, role),
    ).fetchone()
    return str(row["id"])


def disable_source(conn: psycopg.Connection, location: str) -> bool:
    """Disable a registered reconciliation source without deleting its audit history."""
    row = conn.execute(
        "update ignite_flow.reconciliation_sources set enabled = false where location = %s and enabled returning id",
        (location,),
    ).fetchone()
    return row is not None


def list_sources(conn: psycopg.Connection, enabled_only: bool = True) -> list[dict[str, Any]]:
    """Return the registered reconciliation sources."""
    return conn.execute(
        "select id, kind, location, label, role, enabled from ignite_flow.reconciliation_sources where enabled or not %s order by created_at",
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
                conn.execute("select id from ignite_flow.batches where id=%s for update", (run["batch_id"],))
                if conn.execute(
                    """select 1 from ignite_flow.reconciliation_runs where batch_id=%s and product='autopilot'
                       and not es_prueba and owner_proposal is not null""", (run["batch_id"],),
                ).fetchone():
                    raise RuntimeError("This batch already has an owner proposal.")
            proposal = {**run["owner_proposal"], "batch_id": run["batch_id"], "matches": matches, "sources": source_ids,
                        "documents": completed_document_ids, "run": {k: v for k, v in run.items() if k != "owner_proposal"}}
            row = conn.execute(
                """insert into ignite_flow.reconciliation_runs
                   (batch_id, product, status, matched, review, pending, unidentified, report_ready, azure_mirror_pending,
                    owner_proposal, es_prueba, start_mode, initiated_by)
                   values (%s, 'autopilot', 'waiting', %s, %s, %s, %s, false, false, %s, false, %s, %s) returning id""",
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
            """select owner_proposal, started_at from ignite_flow.reconciliation_runs
               where id=%s and product='autopilot' and not es_prueba and status='waiting'
                 and owner_proposal->>'approval_call'=%s for update""", (run_id, call_id),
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
            conn.execute("select pg_advisory_xact_lock(hashtext('ignite_flow.owner_decision'))")
            for document, revision in sorted(proposal.get("revisions", {}).items()):
                if revision:
                    current = conn.execute(
                        """select md5(jsonb_build_array(ignite_extraction_id, rows)::text) as revision
                           from ignite_flow.extractions where document_id=%s for share""", (document,),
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
            """update ignite_flow.reconciliation_runs set finished_at=now(), status=%s, report_ready=%s,
               azure_mirror_pending=%s, report_path=%s, summary=%s, source_snapshots=%s, foundry_reviews=%s,
               owner_proposal=(owner_proposal - 'artifact' - 'run' - 'matches' - 'sources' - 'documents') ||
                  jsonb_build_object('owner_decision', %s::text, 'owner_actor', %s::text,
                                     'owner_reason', %s::text, 'decided_at', now())
               where id=%s""",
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
        """insert into ignite_flow.reconciliation_runs
               (batch_id, product, finished_at, status, matched, review, pending, unidentified, report_path, summary, azure_mirror_pending,
                source_snapshots, report_ready, foundry_reviews, start_mode, initiated_by)
           values (%(batch_id)s, 'autopilot', now(), %(status)s, %(matched)s, %(review)s, %(pending)s, %(unidentified)s,
                   %(report_path)s, %(summary)s, %(status)s = 'done' and %(report_ready)s, %(source_snapshots)s, %(report_ready)s,
                   %(foundry_reviews)s, %(start_mode)s, %(initiated_by)s)
           returning id""",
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
            """select md5(jsonb_build_array(ignite_extraction_id, rows)::text) as revision
               from ignite_flow.extractions where document_id = %s for share""",
            (invoice_document_id,),
        ).fetchone()
        if not expected_revision or not current or current["revision"] != expected_revision:
            raise RuntimeError("The invoice extraction changed during reconciliation. Retry against the current version.")
        scope = invoice_reconciliation_scope(conn, invoice_document_id)
        if not scope or str(scope["document_id"]) != invoice_document_id:
            raise RuntimeError("A new invoice version became current during reconciliation. Retry the correction.")
        conn.execute(
            """with superseded as (
                   update ignite_flow.reconciliation_matches m set superseded_by_run_id = %s
                   from ignite_flow.reconciliation_runs r
                   where m.run_id = r.id and r.status = 'done' and not r.es_prueba
                     and m.invoice_document_id = any(%s::uuid[]) and m.superseded_by_run_id is null
                   returning m.run_id
               )
               update ignite_flow.reconciliation_runs set azure_mirror_pending = true, mirror_version = mirror_version + 1
               where id in (select run_id from superseded)""",
            (run_id, run.get("invoice_document_ids") or [invoice_document_id]),
        )
    for source_id in source_ids:
        conn.execute("insert into ignite_flow.run_sources (run_id, source_id) values (%s, %s) on conflict do nothing", (run_id, source_id))
    _insert_matches(conn, run_id, matches)
    if run.get("status", "done") == "done" and completed_document_ids:
        conn.execute("update ignite_flow.documents set status = 'reconciled', updated_at = now() where id = any(%s)",
                     (completed_document_ids,))
    return run_id


def _insert_matches(conn: psycopg.Connection, run_id: str, matches: list[dict[str, Any]]) -> None:
    """Write outcome rows for a reconciliation run."""
    for match in matches:
        conn.execute(
            """insert into ignite_flow.reconciliation_matches
                   (run_id, invoice_document_id, invoice_source_id, payment_document_id, payment_source_id, outcome, score,
                    invoice_number, invoice_total, payment_amount, payment_reference, reasons, invoice_identity, payment_identity, details)
               values (%(run_id)s, %(invoice_document_id)s, %(invoice_source_id)s, %(payment_document_id)s, %(payment_source_id)s,
                       %(outcome)s, %(score)s, %(invoice_number)s, %(invoice_total)s, %(payment_amount)s, %(payment_reference)s, %(reasons)s,
                       %(invoice_identity)s, %(payment_identity)s, %(details)s)""",
            {"invoice_document_id": None, "invoice_source_id": None, "payment_document_id": None, "payment_source_id": None, "score": 0,
             "invoice_number": "", "invoice_total": None, "payment_amount": None, "payment_reference": "", "reasons": "",
             "invoice_identity": None, "payment_identity": None, **match, "run_id": run_id, "details": Jsonb(match.get("details", {}), dumps=to_json)},
        )

def save_foundry_recommendations(conn: psycopg.Connection, recommendations: dict[str, dict[str, Any]]) -> int:
    """Persist advisory-only Foundry results on their invoice extractions; returns affected rows."""
    updated = 0
    for document_id, payload in recommendations.items():
        cursor = conn.execute(
            """update ignite_flow.extractions
               set foundry_recommendation = %s, foundry_status = %s, foundry_agent = %s
               where document_id = %s""",
            (Jsonb(payload), str(payload.get("status") or "error"), str(payload.get("agent") or ""), document_id),
        )
        updated += cursor.rowcount
    return updated


def save_service_resource(conn: psycopg.Connection, resource: dict[str, Any]) -> None:
    """Upsert safe metadata for one external service in the shared Neon inventory."""
    conn.execute(
        """insert into ignite_flow.service_resources(service_name, resource_id, region, sku, configuration)
           values (%(service_name)s, %(resource_id)s, %(region)s, %(sku)s, %(configuration)s)
           on conflict(service_name) do update set resource_id=excluded.resource_id, region=excluded.region,
             sku=excluded.sku, configuration=excluded.configuration, updated_at=now()""",
        {**resource, "configuration": Jsonb(resource.get("configuration") or {})},
    )


def load_mailbox_state(conn: psycopg.Connection, mailbox: str) -> dict[str, Any]:
    """Where the payment inbox stopped reading (`uidvalidity`, `last_uid`); {} before the first pass of any node."""
    row = conn.execute("select uidvalidity, last_uid from ignite_flow.mailbox_state where mailbox = %s", (mailbox,)).fetchone()
    return {"uidvalidity": row["uidvalidity"], "last_uid": int(row["last_uid"])} if row else {}


def save_mailbox_state(conn: psycopg.Connection, mailbox: str, state: dict[str, Any]) -> None:
    """Store where the payment inbox stopped reading, shared by the desktop and the cloud node."""
    if "last_uid" not in state:
        return
    conn.execute(
        """insert into ignite_flow.mailbox_state (mailbox, uidvalidity, last_uid) values (%s, %s, %s)
           on conflict (mailbox) do update set uidvalidity = excluded.uidvalidity, last_uid = excluded.last_uid, updated_at = now()""",
        (mailbox, str(state.get("uidvalidity") or ""), int(state["last_uid"])),
    )


def acquire_lease(conn: psycopg.Connection, name: str, holder: str, seconds: int) -> bool:
    """Take the named lease for `seconds` when it is free, expired or already ours (one statement, safe behind Neon's pooler)."""
    row = conn.execute(
        """insert into ignite_flow.flow_leases (name, holder, expires_at) values (%(name)s, %(holder)s, now() + make_interval(secs => %(secs)s))
           on conflict (name) do update set holder = excluded.holder, expires_at = excluded.expires_at
           where ignite_flow.flow_leases.expires_at < now() or ignite_flow.flow_leases.holder = excluded.holder
           returning holder""",
        {"name": name, "holder": holder, "secs": seconds},
    ).fetchone()
    return row is not None


def lease_holder(conn: psycopg.Connection, name: str) -> str:
    """Who holds an unexpired lease ('' when it is free)."""
    row = conn.execute("select holder from ignite_flow.flow_leases where name = %s and expires_at >= now()", (name,)).fetchone()
    return row["holder"] if row else ""


def release_lease(conn: psycopg.Connection, name: str, holder: str) -> None:
    """Give the lease back (only when we still hold it)."""
    conn.execute("delete from ignite_flow.flow_leases where name = %s and holder = %s", (name, holder))


def needs_reconciliation(conn: psycopg.Connection) -> bool:
    """True when an extracted payment document belongs to a batch that can be evaluated."""
    row = conn.execute(
        """select exists (
               select 1 from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
               where d.status = 'extracted' and d.batch_id is not null and x.doc_kind = any(%s)
                 and not exists (select 1 from ignite_flow.documents waiting
                     where waiting.batch_id = d.batch_id and waiting.status in ('received', 'failed'))
           ) as pending""",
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
            """select x.rows, d.id as document_id, x.id as autopilot_extraction_id, x.ignite_extraction_id
               from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
               where d.sha256 = %s and d.status in ('extracted', 'reconciled')
                 and x.doc_kind = 'factura' and x.template = 'Invoice_Standard'""",
            (sha256,),
        ).fetchone()
        if row and row["rows"]:
            return {**row, "source": "shared_flow_cache"}
        available = conn.execute("select to_regclass('autopilot_e2e.invoice_extraction_cache') is not null as present").fetchone()
        if not available["present"]:
            return None
        fixture = conn.execute(
            """select e.id as ignite_extraction_id, e.extracted_info
               from autopilot_e2e.invoice_extraction_cache cache
               join ignite.extractions e on e.id = cache.extraction_id
               where cache.sha256 = %s and e.template_used = 'Invoice_Standard'""",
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
        """select d.id as document_id, x.id as autopilot_extraction_id, x.ignite_extraction_id,
                  x.doc_number, x.counterparty, x.amount, x.currency, d.status
           from ignite_flow.extractions x join ignite_flow.documents d on d.id = x.document_id
           where x.doc_kind = 'factura'
             and lower(regexp_replace(x.doc_number, '[[:space:]]+', '', 'g')) = lower(%s)
           order by x.created_at desc, x.id limit 20""",
        (invoice_number,),
    ).fetchall()


def reconciliation_history(conn: psycopg.Connection, reconciliation_id: str | None, limit: int,
                           pending_only: bool = False) -> list[dict[str, Any]]:
    """Read persisted counts, report readiness, and Azure queue state for Autopilot runs.

    Raises:
        psycopg.Error: The Neon history query failed.
    """
    return conn.execute(
        """select id, batch_id, started_at, finished_at, status, matched, review,
                  start_mode, initiated_by, approval_log#>>'{first,alias}' as first_approver,
                  approval_log#>>'{first,level}' as approval_level,
                  approval_log#>>'{final,alias}' as decided_by,
                  coalesce((owner_proposal->>'started_at')::timestamptz, started_at) as process_start,
                  pending, unidentified, report_ready, es_prueba as is_test, azure_mirror_pending,
                  replace(report_path, chr(92), '/') as report_path,
                  case when es_prueba then nullif(summary, '')::jsonb->>'owner_decision'
                       else owner_proposal->>'owner_decision' end as owner_decision,
                  case when es_prueba then nullif(summary, '')::jsonb->'outcomes'
                       else owner_proposal->'items' end as decision_items,
                  case when es_prueba and status = 'waiting' then
                      case when summary::jsonb->>'awaiting_owner' = 'true'
                           then coalesce(summary::jsonb->>'approval_call', id::text) end
                  when not es_prueba and status='waiting' then owner_proposal->>'approval_call'
                  end as approval_call, outstanding.cases as review_cases,
                  (select jsonb_agg(m.details->'foundry' order by m.id)
                     from ignite_flow.reconciliation_matches m
                    where m.run_id = reconciliation_runs.id and m.details ? 'foundry') as foundry_results,
                  case when es_prueba and %s::uuid is not null
                       then nullif(summary, '')::jsonb->'invoice_inputs' end as invoice_inputs
           from ignite_flow.reconciliation_runs
           left join lateral (
               select jsonb_object_agg(key, value) as cases
               from jsonb_each(foundry_reviews)
               where not es_prueba and status = 'done' and report_ready and value->'decision' is null
           ) outstanding on true
           where product = 'autopilot' and (%s::uuid is null or id = %s::uuid)
             and (not %s or outstanding.cases is not null or (status='waiting' and owner_proposal is not null)
                  or case when es_prueba and status = 'waiting'
                                 then summary::jsonb->>'awaiting_owner' = 'true' else false end)
           order by started_at desc, id desc limit %s""",
        (reconciliation_id, reconciliation_id, reconciliation_id, pending_only, limit),
    ).fetchall()


def reconciliation_reviews(conn: psycopg.Connection, run_id: str) -> dict[str, Any] | None:
    """Read saved human review cases for one completed operational reconciliation.

    Raises:
        psycopg.Error: Neon could not read the review cases.
    """
    row = conn.execute(
        """select foundry_reviews from ignite_flow.reconciliation_runs
           where id = %s and product = 'autopilot' and status = 'done' and report_ready and not es_prueba""",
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
        """update ignite_flow.reconciliation_runs
           set foundry_reviews = jsonb_set(foundry_reviews, array[%s::text, 'decision'],
               jsonb_build_object('value', %s::text, 'reason', %s::text, 'actor', %s::text, 'decided_at', now()), true)
           where id = %s and product = 'autopilot' and status = 'done' and report_ready and not es_prueba
             and foundry_reviews ? %s and foundry_reviews->%s::text->'decision' is null
           returning coalesce((owner_proposal->>'started_at')::timestamptz, started_at) as process_start""",
        (case_id, decision, reason, actor, run_id, case_id, case_id),
    ).fetchone()
    return row["process_start"].isoformat() if row else None


def advisory_history(conn: psycopg.Connection, keys: list[dict[str, Any]], per_case: int) -> list[dict[str, Any]]:
    """Read bounded prior outcomes for exact invoice documents or exact payment identities.

    Raises:
        psycopg.Error: Neon could not read the history.
    """
    return conn.execute(
        """select k.case_id, h.outcome, h.finished_on, h.score, h.superseded, h.payment_matches
           from jsonb_to_recordset(%s) as k(
               case_id text, invoice_document_id uuid, invoice_sha256 text,
               payment_document_id uuid, payment_sha256 text, payment_identity text
           )
           left join ignite_flow.documents d on d.sha256 = k.invoice_sha256
           left join ignite_flow.documents p on p.sha256 = k.payment_sha256
           cross join lateral (
               select m.outcome, (r.finished_at at time zone 'UTC')::date as finished_on,
                      m.score, m.superseded_by_run_id is not null as superseded,
                      coalesce(m.payment_document_id = coalesce(k.payment_document_id, p.id)
                               and m.payment_identity = k.payment_identity, false) as payment_matches
               from ignite_flow.reconciliation_matches m
               join ignite_flow.reconciliation_runs r on r.id = m.run_id
               where r.product = 'autopilot' and r.status = 'done' and r.report_ready and not r.es_prueba
                 and m.outcome in ('matched', 'review', 'pending', 'unidentified', 'not_in_registry', 'unusable', 'no_charge')
                 and (m.invoice_document_id = coalesce(k.invoice_document_id, d.id)
                      or (m.payment_document_id = coalesce(k.payment_document_id, p.id)
                          and m.payment_identity = k.payment_identity))
               order by r.finished_at desc nulls last, m.id desc limit %s
           ) h""",
        (Jsonb(keys), per_case),
    ).fetchall()


def batch_summaries(conn: psycopg.Connection, limit: int = 5) -> list[dict[str, Any]]:
    """Newest batches with document counts and reject reasons."""
    batches = conn.execute("select * from ignite_flow.v_batch_summary order by created_at desc limit %s", (limit,)).fetchall()
    for batch in batches:
        batch["reasons"] = {
            row["reject_reason"]: row["n"]
            for row in conn.execute(
                """select reject_reason, count(*) as n from (
                       select reject_reason from ignite_flow.inbound_messages where batch_id = %(b)s and status = 'rejected'
                       union all select reject_reason from ignite_flow.documents where batch_id = %(b)s and status = 'rejected'
                   ) r group by reject_reason""",
                {"b": batch["id"]},
            ).fetchall()
        }
    return batches


def search_ignite_chunks(conn: psycopg.Connection, query_vector: str, limit: int) -> list[dict[str, Any]]:
    """Nearest Ignite API RAG chunks to a query embedding (cosine), with their extraction."""
    if not conn.execute("select to_regclass('ignite.extraction_chunks') is not null as ok").fetchone()["ok"]:
        return []
    return conn.execute(
        """select ie.id, ie.file_name, ie.template_used, ie.created_at, c.content, 1 - (c.embedding <=> %s::vector) as score
           from ignite.extraction_chunks c join ignite.extractions ie on ie.id = c.extraction_id
           order by c.embedding <=> %s::vector limit %s""",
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
