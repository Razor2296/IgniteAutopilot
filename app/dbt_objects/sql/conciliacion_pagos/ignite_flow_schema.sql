-- Create the Ignite Flow schema
create schema if not exists ignite_flow;

-- Create table batches
create table if not exists ignite_flow.batches (
    id          uuid not null default gen_random_uuid(),
    origin      text not null,
    product     text not null,
    label       text not null default '',
    status      text not null default 'open',
    created_at  timestamptz not null default now(),
    closed_at   timestamptz
);

-- Create table inbound_messages
create table if not exists ignite_flow.inbound_messages (
    id             uuid not null default gen_random_uuid(),
    message_id     text not null,
    mailbox        text not null,
    uid            text not null default '',
    sender         text not null default '',
    subject        text not null default '',
    received_at    timestamptz,
    status         text not null,
    reject_reason  text,
    batch_id       uuid,
    created_at     timestamptz not null default now()
);

-- Create table documents
create table if not exists ignite_flow.documents (
    id             uuid not null default gen_random_uuid(),
    sha256         text not null,
    file_name      text not null,
    mime_type      text not null default '',
    size_bytes     bigint not null default 0,
    origin         text not null,
    product        text not null,
    message_id     uuid,
    batch_id       uuid,
    local_path     text not null default '',
    status         text not null,
    reject_reason  text,
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now()
);

-- Create table extractions
create table if not exists ignite_flow.extractions (
    id                    uuid not null default gen_random_uuid(),
    document_id           uuid not null,
    ignite_extraction_id  uuid,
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

-- Create table reconciliation_sources
create table if not exists ignite_flow.reconciliation_sources (
    id          uuid not null default gen_random_uuid(),
    kind        text not null,
    location    text not null,
    label       text not null default '',
    enabled     boolean not null default true,
    created_at  timestamptz not null default now()
);

-- Create table reconciliation_runs
create table if not exists ignite_flow.reconciliation_runs (
    id            uuid not null default gen_random_uuid(),
    batch_id      uuid,
    product       text not null,
    started_at    timestamptz not null default now(),
    finished_at   timestamptz,
    status        text not null,
    matched       integer not null default 0,
    review        integer not null default 0,
    pending       integer not null default 0,
    unidentified  integer not null default 0,
    report_path   text not null default '',
    summary       text not null default ''
);

alter table ignite_flow.reconciliation_runs add column if not exists foundry_reviews jsonb not null default '{}';
alter table ignite_flow.reconciliation_runs add column if not exists owner_proposal jsonb;

-- Queue newly completed runs for publication to Azure SQL.
alter table ignite_flow.reconciliation_runs add column if not exists azure_mirror_pending boolean not null default false;
alter table ignite_flow.reconciliation_runs add column if not exists report_ready boolean not null default true;
alter table ignite_flow.reconciliation_runs add column if not exists es_prueba boolean not null default false;
alter table ignite_flow.reconciliation_runs add column if not exists mirror_version bigint not null default 0;
alter table ignite_flow.reconciliation_runs add column if not exists source_snapshots jsonb not null default '{}';

-- Create table run_sources
create table if not exists ignite_flow.run_sources (
    run_id     uuid not null,
    source_id  uuid not null
);

-- Source IDs retired by an explicit Type 1 overwrite; the rows themselves are replaced.
alter table ignite_flow.extractions add column if not exists superseded_ignite_ids uuid[] not null default '{}';

-- Create table reconciliation_matches
create table if not exists ignite_flow.reconciliation_matches (
    id                    uuid not null default gen_random_uuid(),
    run_id                uuid not null,
    invoice_document_id   uuid,
    payment_document_id   uuid,
    payment_source_id     uuid,
    outcome               text not null,
    score                 integer not null default 0,
    invoice_number        text not null default '',
    invoice_total         numeric(18, 2),
    payment_amount        numeric(18, 2),
    payment_reference     text not null default '',
    reasons               text not null default ''
);

-- Additive columns for existing installations; table constraints live in ignite_flow_constraints.sql.
alter table ignite_flow.reconciliation_sources add column if not exists role text not null default 'payments';
alter table ignite_flow.reconciliation_matches add column if not exists invoice_source_id uuid;
alter table ignite_flow.reconciliation_matches add column if not exists invoice_identity text;
alter table ignite_flow.reconciliation_matches add column if not exists payment_identity text;
alter table ignite_flow.reconciliation_matches add column if not exists details jsonb not null default '{}';
alter table ignite_flow.reconciliation_matches add column if not exists superseded_by_run_id uuid;

create unique index if not exists active_matches_invoice_identity_uidx
    on ignite_flow.reconciliation_matches (invoice_identity)
    where outcome = 'matched' and invoice_identity is not null and superseded_by_run_id is null;
create unique index if not exists active_matches_payment_identity_uidx
    on ignite_flow.reconciliation_matches (payment_identity)
    where outcome = 'matched' and payment_identity is not null and superseded_by_run_id is null;

create table if not exists ignite_flow.mailbox_state (
    mailbox      text,
    uidvalidity  text not null default '',
    last_uid     bigint not null default 0,
    updated_at   timestamptz not null default now()
);

create table if not exists ignite_flow.flow_leases (
    name        text,
    holder      text not null,
    expires_at  timestamptz not null
);

-- File metadata: extension, media category (image, video, audio, pdf, office, spreadsheet, text, other), size in MB and
-- how many times the same file (same SHA-256) arrived again: a repeat is never extracted twice.
alter table ignite_flow.documents add column if not exists file_extension text not null default '';
alter table ignite_flow.documents add column if not exists media_category text not null default 'other';
alter table ignite_flow.documents add column if not exists size_mb numeric(12, 3)
    generated always as (round(size_bytes / 1048576.0, 3)) stored;
alter table ignite_flow.documents add column if not exists times_received integer not null default 1;
alter table ignite_flow.documents add column if not exists last_received_at timestamptz not null default now();
alter table ignite_flow.documents add column if not exists blob_container text not null default '';
alter table ignite_flow.documents add column if not exists blob_name text not null default '';
alter table ignite_flow.documents add column if not exists blob_url text not null default '';
alter table ignite_flow.documents add column if not exists eventgrid_event_id text not null default '';
alter table ignite_flow.documents add column if not exists service_metadata jsonb not null default '{}'::jsonb;

-- Processing statistics: one row per Ignite API / Gemini call made for a document (tokens in/out/total, the duration
-- Autopilot measured and the one the service reported, the outcome).
create table if not exists ignite_flow.processing_stats (
    id                   uuid not null default gen_random_uuid(),
    document_id          uuid,
    product              text not null default 'autopilot',
    step                 text not null,
    service              text not null,
    provider             text not null default '',
    model                text not null default '',
    status               text not null,
    input_tokens         integer,
    output_tokens        integer,
    total_tokens         integer,
    duration_ms          integer not null,
    service_duration_ms  integer,
    error                text not null default '',
    created_at           timestamptz not null default now()
);
create index if not exists processing_stats_document_idx on ignite_flow.processing_stats (document_id);
create index if not exists processing_stats_created_idx on ignite_flow.processing_stats (created_at desc);

create index if not exists documents_batch_idx on ignite_flow.documents (batch_id);
create index if not exists documents_status_idx on ignite_flow.documents (status, updated_at desc);
create index if not exists messages_batch_idx on ignite_flow.inbound_messages (batch_id);
create index if not exists matches_run_idx on ignite_flow.reconciliation_matches (run_id);

create table if not exists ignite_flow.event_deliveries (
    event_id text,
    document_id uuid not null,
    blob_name text not null,
    topic text not null default '',
    subject text not null default '',
    event_type text not null default '',
    event_time timestamptz,
    status text not null,
    attempt integer not null default 1,
    error text not null default '',
    received_at timestamptz not null default now(),
    completed_at timestamptz
);

create table if not exists ignite_flow.service_resources (
    service_name text,
    resource_id text not null default '',
    region text not null default '',
    sku text not null default '',
    configuration jsonb not null default '{}'::jsonb,
    updated_at timestamptz not null default now()
);
create index if not exists event_deliveries_recovery_idx on ignite_flow.event_deliveries (status, received_at);

alter table ignite_flow.extractions add column if not exists foundry_recommendation jsonb not null default '{}'::jsonb;
alter table ignite_flow.extractions add column if not exists foundry_status text not null default 'not_run';
alter table ignite_flow.extractions add column if not exists foundry_agent text not null default '';

create or replace view ignite_flow.v_batch_summary as
select b.id, b.origin, b.product, b.label, b.status, b.created_at,
       count(d.id)                                              as documents,
       count(d.id) filter (where d.status = 'extracted')        as extracted,
       count(d.id) filter (where d.status = 'reconciled')       as reconciled,
       count(d.id) filter (where d.status = 'rejected')         as rejected,
       count(d.id) filter (where d.status = 'failed')           as failed
from ignite_flow.batches b
left join ignite_flow.documents d on d.batch_id = b.id
-- The table bootstrap runs before the primary-key constraints are installed.
group by b.id, b.origin, b.product, b.label, b.status, b.created_at;
