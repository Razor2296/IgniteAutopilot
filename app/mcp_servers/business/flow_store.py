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
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from backend.core.settings import database_url
from backend.core.tuning import tuning

logger = logging.getLogger(__name__)

SEARCH_PATH = "ignite_flow,ignite,public,extensions"
"""Schemas visible to the flow queries (pgvector lives in `extensions`)."""

CONNECT_TIMEOUT_SECONDS = tuning("flow_store", "connect_timeout_seconds")
"""Timeout of one Neon connection."""

LINK_WINDOW_MINUTES = tuning("flow_store", "link_window_minutes")
"""How long after a flow document an Ignite API extraction may appear to be linked to it.

Ignite API stores its temporary upload name, so the link uses size, template, extension and time."""

ADOPT_DELAY_MINUTES = tuning("flow_store", "adopt_delay_minutes")
"""Age an Ignite API extraction must reach before it counts as processed by another client (Autopilot's
own extractions are persisted asynchronously and get linked first)."""

DOCUMENT_STATUSES = ("received", "rejected", "extracted", "failed", "reconciled")
"""Lifecycle of a document in the flow."""

REJECT_REASONS = ("spam", "no_attachment", "not_payment", "corrupt", "virus", "unsupported", "duplicate")
"""Why a message or an attachment was not processed."""

PAYMENT_KINDS = ("factura", "estado_cuenta", "comprobante_pago", "pagos_excel")
"""Document kinds that take part in a payment reconciliation."""

SCHEMA_SQL = """
create schema if not exists ignite_flow;

create table if not exists ignite_flow.batches (
    id          uuid primary key default gen_random_uuid(),
    origin      text not null check (origin in ('email', 'chat', 'folder', 'manual', 'ignite_api')),
    product     text not null check (product in ('autopilot', 'chat', 'api')),
    label       text not null default '',
    status      text not null default 'open' check (status in ('open', 'processed', 'reconciled')),
    created_at  timestamptz not null default now(),
    closed_at   timestamptz
);

create table if not exists ignite_flow.inbound_messages (
    id             uuid primary key default gen_random_uuid(),
    message_id     text not null unique,
    mailbox        text not null,
    uid            text not null default '',
    sender         text not null default '',
    subject        text not null default '',
    received_at    timestamptz,
    status         text not null check (status in ('accepted', 'rejected')),
    reject_reason  text check (reject_reason is null or reject_reason in ('spam', 'no_attachment', 'not_payment', 'corrupt', 'virus', 'unsupported', 'duplicate')),
    batch_id       uuid references ignite_flow.batches (id) on delete set null,
    created_at     timestamptz not null default now()
);

create table if not exists ignite_flow.documents (
    id             uuid primary key default gen_random_uuid(),
    sha256         text not null unique,
    file_name      text not null,
    mime_type      text not null default '',
    size_bytes     bigint not null default 0,
    origin         text not null check (origin in ('email', 'chat', 'folder', 'manual', 'ignite_api')),
    product        text not null check (product in ('autopilot', 'chat', 'api')),
    message_id     uuid references ignite_flow.inbound_messages (id) on delete set null,
    batch_id       uuid references ignite_flow.batches (id) on delete set null,
    local_path     text not null default '',
    status         text not null check (status in ('received', 'rejected', 'extracted', 'failed', 'reconciled')),
    reject_reason  text check (reject_reason is null or reject_reason in ('spam', 'no_attachment', 'not_payment', 'corrupt', 'virus', 'unsupported', 'duplicate')),
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now()
);

create table if not exists ignite_flow.extractions (
    id                    uuid primary key default gen_random_uuid(),
    document_id           uuid not null unique references ignite_flow.documents (id) on delete cascade,
    ignite_extraction_id  uuid unique,
    template              text not null default '',
    doc_kind              text not null default 'otro',
    amount                numeric(18, 2),
    currency              text not null default '',
    doc_date              date,
    counterparty          text not null default '',
    doc_number            text not null default '',
    via                   text not null default '',
    rows                  jsonb not null default '[]'::jsonb,
    insights              jsonb not null default '{}'::jsonb,
    created_at            timestamptz not null default now()
);

create table if not exists ignite_flow.reconciliation_sources (
    id          uuid primary key default gen_random_uuid(),
    kind        text not null check (kind in ('excel', 'folder', 'database')),
    location    text not null unique,
    label       text not null default '',
    enabled     boolean not null default true,
    created_at  timestamptz not null default now()
);

create table if not exists ignite_flow.reconciliation_runs (
    id            uuid primary key default gen_random_uuid(),
    batch_id      uuid references ignite_flow.batches (id) on delete set null,
    product       text not null check (product in ('autopilot', 'chat', 'api')),
    started_at    timestamptz not null default now(),
    finished_at   timestamptz,
    status        text not null check (status in ('done', 'failed')),
    matched       integer not null default 0,
    review        integer not null default 0,
    pending       integer not null default 0,
    unidentified  integer not null default 0,
    report_path   text not null default '',
    summary       text not null default ''
);

create table if not exists ignite_flow.run_sources (
    run_id     uuid not null references ignite_flow.reconciliation_runs (id) on delete cascade,
    source_id  uuid not null references ignite_flow.reconciliation_sources (id) on delete cascade,
    primary key (run_id, source_id)
);

create table if not exists ignite_flow.reconciliation_matches (
    id                    uuid primary key default gen_random_uuid(),
    run_id                uuid not null references ignite_flow.reconciliation_runs (id) on delete cascade,
    invoice_document_id   uuid references ignite_flow.documents (id) on delete set null,
    payment_document_id   uuid references ignite_flow.documents (id) on delete set null,
    payment_source_id     uuid references ignite_flow.reconciliation_sources (id) on delete set null,
    outcome               text not null,
    score                 integer not null default 0,
    invoice_number        text not null default '',
    invoice_total         numeric(18, 2),
    payment_amount        numeric(18, 2),
    payment_reference     text not null default '',
    reasons               text not null default ''
);

alter table ignite_flow.reconciliation_sources add column if not exists role text not null default 'payments';
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'reconciliation_sources_role_check') then
        alter table ignite_flow.reconciliation_sources
            add constraint reconciliation_sources_role_check check (role in ('payments', 'invoices'));
    end if;
end $$;
alter table ignite_flow.reconciliation_matches drop constraint if exists reconciliation_matches_outcome_check;
alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_outcome_check
    check (outcome in ('matched', 'review', 'pending', 'unidentified', 'bank_charge', 'validated', 'not_in_registry'));
alter table ignite_flow.reconciliation_matches add column if not exists invoice_source_id uuid
    references ignite_flow.reconciliation_sources (id) on delete set null;

create table if not exists ignite_flow.mailbox_state (
    mailbox      text primary key,
    uidvalidity  text not null default '',
    last_uid     bigint not null default 0,
    updated_at   timestamptz not null default now()
);

create table if not exists ignite_flow.flow_leases (
    name        text primary key,
    holder      text not null,
    expires_at  timestamptz not null
);

create index if not exists documents_batch_idx on ignite_flow.documents (batch_id);
create index if not exists documents_status_idx on ignite_flow.documents (status, updated_at desc);
create index if not exists messages_batch_idx on ignite_flow.inbound_messages (batch_id);
create index if not exists matches_run_idx on ignite_flow.reconciliation_matches (run_id);

do $$
begin
    if to_regclass('ignite.extractions') is not null and not exists (
        select 1 from pg_constraint where conname = 'extractions_ignite_extraction_fk'
    ) then
        alter table ignite_flow.extractions
            add constraint extractions_ignite_extraction_fk foreign key (ignite_extraction_id)
            references ignite.extractions (id) on delete set null;
    end if;
end $$;

create or replace view ignite_flow.v_batch_summary as
select b.id, b.origin, b.product, b.label, b.status, b.created_at,
       count(d.id)                                              as documents,
       count(d.id) filter (where d.status = 'extracted')        as extracted,
       count(d.id) filter (where d.status = 'reconciled')       as reconciled,
       count(d.id) filter (where d.status = 'rejected')         as rejected,
       count(d.id) filter (where d.status = 'failed')           as failed
from ignite_flow.batches b
left join ignite_flow.documents d on d.batch_id = b.id
group by b.id;
"""
"""Idempotent DDL of the shared schema (Ignite Chat reads `v_batch_summary` and the tables in phase 2)."""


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
    """Email attachments still 'received' after `minutes` (their extraction was interrupted) that have a local copy to retry."""
    return conn.execute(
        """select id, file_name, local_path from ignite_flow.documents
           where status = 'received' and origin = 'email' and local_path <> '' and updated_at < now() - make_interval(mins => %s)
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


def upsert_document(conn: psycopg.Connection, data: dict[str, Any]) -> tuple[str, str]:
    """Insert a document by SHA-256 (or keep the existing one) and return (id, status before this call)."""
    existing = conn.execute("select id, status from ignite_flow.documents where sha256 = %s", (data["sha256"],)).fetchone()
    if existing:
        conn.execute(
            "update ignite_flow.documents set batch_id = coalesce(batch_id, %s), message_id = coalesce(message_id, %s), updated_at = now() where id = %s",
            (data.get("batch_id"), data.get("message_id"), existing["id"]),
        )
        return str(existing["id"]), existing["status"]
    row = conn.execute(
        """insert into ignite_flow.documents
               (sha256, file_name, mime_type, size_bytes, origin, product, message_id, batch_id, local_path, status, reject_reason)
           values (%(sha256)s, %(file_name)s, %(mime_type)s, %(size_bytes)s, %(origin)s, %(product)s, %(message_id)s, %(batch_id)s,
                   %(local_path)s, %(status)s, %(reject_reason)s)
           returning id""",
        {"mime_type": "", "message_id": None, "batch_id": None, "local_path": "", "reject_reason": None, **data},
    ).fetchone()
    return str(row["id"]), ""


def set_document_status(conn: psycopg.Connection, document_id: str, status: str, reason: str | None = None) -> None:
    """Move a document along its lifecycle."""
    conn.execute(
        "update ignite_flow.documents set status = %s, reject_reason = %s, updated_at = now() where id = %s", (status, reason, document_id),
    )


def save_extraction(conn: psycopg.Connection, document_id: str, data: dict[str, Any]) -> None:
    """Insert or replace the extraction of a document (key fields, rows, insights)."""
    values = {
        "document_id": document_id, "ignite_extraction_id": None, "template": "", "doc_kind": "otro", "amount": None,
        "currency": "", "doc_date": None, "counterparty": "", "doc_number": "", "via": "", **data,
    }
    values["rows"] = Jsonb(data.get("rows") or [], dumps=to_json)
    values["insights"] = Jsonb(data.get("insights") or {}, dumps=to_json)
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
                  and not exists (select 1 from ignite_flow.extractions taken where taken.ignite_extraction_id = ie.id)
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
        """select ie.id, ie.created_at, ie.template_used, ie.file_name, ie.file_type, ie.file_size_bytes, ie.extracted_info
           from ignite.extractions ie
           where not exists (select 1 from ignite_flow.extractions fx where fx.ignite_extraction_id = ie.id)
             and ie.created_at < now() - interval '1 minute' * %s
           order by ie.created_at asc limit %s""",
        (ADOPT_DELAY_MINUTES, limit),
    ).fetchall()


def reconcilable_documents(conn: psycopg.Connection, batch_id: str | None = None) -> list[dict[str, Any]]:
    """Extracted payment documents (one batch, or every one not reconciled yet) with their rows."""
    return conn.execute(
        """select d.id, d.file_name, d.local_path, d.batch_id, x.doc_kind, x.rows
           from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
           where x.doc_kind = any(%(kinds)s)
             and ((%(batch)s::uuid is null and d.status = 'extracted')
                  or (d.batch_id = %(batch)s::uuid and d.status in ('extracted', 'reconciled')))
           order by d.created_at""",
        {"kinds": list(PAYMENT_KINDS), "batch": batch_id},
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


def list_sources(conn: psycopg.Connection, enabled_only: bool = True) -> list[dict[str, Any]]:
    """Return the registered reconciliation sources."""
    return conn.execute(
        "select id, kind, location, label, role, enabled from ignite_flow.reconciliation_sources where enabled or not %s order by created_at",
        (enabled_only,),
    ).fetchall()


def save_run(conn: psycopg.Connection, run: dict[str, Any], source_ids: list[str], matches: list[dict[str, Any]]) -> str:
    """Store a reconciliation run, the sources it used and every outcome row; returns the run id."""
    row = conn.execute(
        """insert into ignite_flow.reconciliation_runs
               (batch_id, product, finished_at, status, matched, review, pending, unidentified, report_path, summary)
           values (%(batch_id)s, 'autopilot', now(), %(status)s, %(matched)s, %(review)s, %(pending)s, %(unidentified)s, %(report_path)s, %(summary)s)
           returning id""",
        {"batch_id": None, "status": "done", "matched": 0, "review": 0, "pending": 0, "unidentified": 0, "report_path": "", "summary": "", **run},
    ).fetchone()
    run_id = str(row["id"])
    for source_id in source_ids:
        conn.execute("insert into ignite_flow.run_sources (run_id, source_id) values (%s, %s) on conflict do nothing", (run_id, source_id))
    for match in matches:
        conn.execute(
            """insert into ignite_flow.reconciliation_matches
                   (run_id, invoice_document_id, invoice_source_id, payment_document_id, payment_source_id, outcome, score,
                    invoice_number, invoice_total, payment_amount, payment_reference, reasons)
               values (%(run_id)s, %(invoice_document_id)s, %(invoice_source_id)s, %(payment_document_id)s, %(payment_source_id)s,
                       %(outcome)s, %(score)s, %(invoice_number)s, %(invoice_total)s, %(payment_amount)s, %(payment_reference)s, %(reasons)s)""",
            {"invoice_document_id": None, "invoice_source_id": None, "payment_document_id": None, "payment_source_id": None, "score": 0,
             "invoice_number": "", "invoice_total": None, "payment_amount": None, "payment_reference": "", "reasons": "", **match, "run_id": run_id},
        )
    matched_docs = [m[key] for m in matches if m["outcome"] == "matched" for key in ("invoice_document_id", "payment_document_id") if m.get(key)]
    if matched_docs:
        conn.execute("update ignite_flow.documents set status = 'reconciled', updated_at = now() where id = any(%s)", (matched_docs,))
    return run_id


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
    """True when a payment document was extracted after the newest reconciliation run and is still unreconciled."""
    row = conn.execute(
        """select exists (
               select 1 from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
               where d.status = 'extracted' and x.doc_kind = any(%s)
                 and x.created_at > coalesce((select max(finished_at) from ignite_flow.reconciliation_runs where status = 'done'), '-infinity')
           ) as pending""",
        (list(PAYMENT_KINDS),),
    ).fetchone()
    return bool(row["pending"])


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
