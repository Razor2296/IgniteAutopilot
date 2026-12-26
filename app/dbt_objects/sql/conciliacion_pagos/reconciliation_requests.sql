create schema if not exists ignite_flow;

-- Short-lived payloads shared by the MCP process and the dbt model.
create table if not exists ignite_flow.reconciliation_requests (
    id uuid primary key,
    operation text not null check (operation in ('match', 'validate', 'invoice_amounts')),
    payload jsonb not null,
    result jsonb,
    created_at timestamptz not null default now()
);

do $migration$
begin
    if exists (
        select 1 from pg_constraint
        where conrelid = 'ignite_flow.reconciliation_requests'::regclass
          and conname = 'reconciliation_requests_operation_check'
          and pg_get_constraintdef(oid) not like '%invoice_amounts%'
    ) then
        alter table ignite_flow.reconciliation_requests
            drop constraint reconciliation_requests_operation_check,
            add constraint reconciliation_requests_operation_check
                check (operation in ('match', 'validate', 'invoice_amounts'));
    end if;
end
$migration$;
