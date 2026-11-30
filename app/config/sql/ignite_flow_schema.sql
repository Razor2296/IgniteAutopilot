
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
    check (outcome in ('matched', 'review', 'pending', 'unidentified', 'bank_charge', 'validated', 'not_in_registry', 'unusable'));
alter table ignite_flow.reconciliation_matches add column if not exists invoice_source_id uuid
    references ignite_flow.reconciliation_sources (id) on delete set null;

alter table ignite_flow.reconciliation_runs drop constraint if exists reconciliation_runs_status_check;
alter table ignite_flow.reconciliation_runs add constraint reconciliation_runs_status_check
    check (status in ('done', 'failed', 'waiting'));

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
    id                   uuid primary key default gen_random_uuid(),
    document_id          uuid references ignite_flow.documents (id) on delete cascade,
    product              text not null default 'autopilot' check (product in ('autopilot', 'chat', 'api')),
    step                 text not null,
    service              text not null,
    provider             text not null default '',
    model                text not null default '',
    status               text not null check (status in ('ok', 'error')),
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
    event_id text primary key,
    document_id uuid not null references ignite_flow.documents(id) on delete cascade,
    blob_name text not null,
    topic text not null default '',
    subject text not null default '',
    event_type text not null default '',
    event_time timestamptz,
    status text not null check (status in ('processing', 'completed', 'failed', 'dead_lettered')),
    attempt integer not null default 1,
    error text not null default '',
    received_at timestamptz not null default now(),
    completed_at timestamptz
);

create table if not exists ignite_flow.service_resources (
    service_name text primary key,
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
