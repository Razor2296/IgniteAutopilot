create schema if not exists ignite_flow;

-- Short-lived payloads shared by the MCP process and the dbt model.
create table if not exists ignite_flow.reconciliation_requests (
    id uuid primary key,
    operation text not null check (operation in ('match', 'validate')),
    payload jsonb not null,
    result jsonb,
    created_at timestamptz not null default now()
);
