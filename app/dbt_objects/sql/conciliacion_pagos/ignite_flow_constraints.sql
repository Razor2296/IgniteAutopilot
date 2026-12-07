-- Constraints for the shared Ignite Flow schema.
-- Kept separate from ignite_flow_schema.sql so table/column DDL and relational rules can be reviewed independently.
-- Safe to reapply: fixed constraint names are checked before creation.
do $$
begin
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.batches'::regclass and conname = 'batches_pkey') then
        alter table ignite_flow.batches add constraint batches_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.batches'::regclass and conname = 'batches_origin_check') then
        alter table ignite_flow.batches add constraint batches_origin_check check (origin in ('email', 'chat', 'folder', 'manual', 'ignite_api'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.batches'::regclass and conname = 'batches_product_check') then
        alter table ignite_flow.batches add constraint batches_product_check check (product in ('autopilot', 'chat', 'api'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.batches'::regclass and conname = 'batches_status_check') then
        alter table ignite_flow.batches add constraint batches_status_check check (status in ('open', 'processed', 'reconciled'));
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.inbound_messages'::regclass and conname = 'inbound_messages_pkey') then
        alter table ignite_flow.inbound_messages add constraint inbound_messages_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.inbound_messages'::regclass and conname = 'inbound_messages_message_id_key') then
        alter table ignite_flow.inbound_messages add constraint inbound_messages_message_id_key unique (message_id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.inbound_messages'::regclass and conname = 'inbound_messages_status_check') then
        alter table ignite_flow.inbound_messages add constraint inbound_messages_status_check check (status in ('accepted', 'rejected'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.inbound_messages'::regclass and conname = 'inbound_messages_reject_reason_check') then
        alter table ignite_flow.inbound_messages add constraint inbound_messages_reject_reason_check check (reject_reason is null or reject_reason in ('spam', 'no_attachment', 'not_payment', 'corrupt', 'virus', 'unsupported', 'duplicate'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.inbound_messages'::regclass and conname = 'inbound_messages_batch_id_fkey') then
        alter table ignite_flow.inbound_messages add constraint inbound_messages_batch_id_fkey foreign key (batch_id) references ignite_flow.batches (id) on delete set null;
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_pkey') then
        alter table ignite_flow.documents add constraint documents_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_sha256_key') then
        alter table ignite_flow.documents add constraint documents_sha256_key unique (sha256);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_origin_check') then
        alter table ignite_flow.documents add constraint documents_origin_check check (origin in ('email', 'chat', 'folder', 'manual', 'ignite_api'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_product_check') then
        alter table ignite_flow.documents add constraint documents_product_check check (product in ('autopilot', 'chat', 'api'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_status_check') then
        alter table ignite_flow.documents add constraint documents_status_check check (status in ('received', 'rejected', 'extracted', 'failed', 'reconciled'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_reject_reason_check') then
        alter table ignite_flow.documents add constraint documents_reject_reason_check check (reject_reason is null or reject_reason in ('spam', 'no_attachment', 'not_payment', 'corrupt', 'virus', 'unsupported', 'duplicate'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_message_id_fkey') then
        alter table ignite_flow.documents add constraint documents_message_id_fkey foreign key (message_id) references ignite_flow.inbound_messages (id) on delete set null;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.documents'::regclass and conname = 'documents_batch_id_fkey') then
        alter table ignite_flow.documents add constraint documents_batch_id_fkey foreign key (batch_id) references ignite_flow.batches (id) on delete set null;
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.extractions'::regclass and conname = 'extractions_pkey') then
        alter table ignite_flow.extractions add constraint extractions_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.extractions'::regclass and conname = 'extractions_document_id_key') then
        alter table ignite_flow.extractions add constraint extractions_document_id_key unique (document_id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.extractions'::regclass and conname = 'extractions_ignite_extraction_id_key') then
        alter table ignite_flow.extractions add constraint extractions_ignite_extraction_id_key unique (ignite_extraction_id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.extractions'::regclass and conname = 'extractions_document_id_fkey') then
        alter table ignite_flow.extractions add constraint extractions_document_id_fkey foreign key (document_id) references ignite_flow.documents (id) on delete cascade;
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_sources'::regclass and conname = 'reconciliation_sources_pkey') then
        alter table ignite_flow.reconciliation_sources add constraint reconciliation_sources_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_sources'::regclass and conname = 'reconciliation_sources_location_key') then
        alter table ignite_flow.reconciliation_sources add constraint reconciliation_sources_location_key unique (location);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_sources'::regclass and conname = 'reconciliation_sources_kind_check') then
        alter table ignite_flow.reconciliation_sources add constraint reconciliation_sources_kind_check check (kind in ('excel', 'folder', 'database'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_sources'::regclass and conname = 'reconciliation_sources_role_check') then
        alter table ignite_flow.reconciliation_sources add constraint reconciliation_sources_role_check check (role in ('payments', 'invoices'));
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_runs'::regclass and conname = 'reconciliation_runs_pkey') then
        alter table ignite_flow.reconciliation_runs add constraint reconciliation_runs_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_runs'::regclass and conname = 'reconciliation_runs_batch_id_fkey') then
        alter table ignite_flow.reconciliation_runs add constraint reconciliation_runs_batch_id_fkey foreign key (batch_id) references ignite_flow.batches (id) on delete set null;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_runs'::regclass and conname = 'reconciliation_runs_product_check') then
        alter table ignite_flow.reconciliation_runs add constraint reconciliation_runs_product_check check (product in ('autopilot', 'chat', 'api'));
    end if;
    alter table ignite_flow.reconciliation_runs drop constraint if exists reconciliation_runs_status_check;
    alter table ignite_flow.reconciliation_runs add constraint reconciliation_runs_status_check check (status in ('done', 'failed', 'waiting'));

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.run_sources'::regclass and conname = 'run_sources_pkey') then
        alter table ignite_flow.run_sources add constraint run_sources_pkey primary key (run_id, source_id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.run_sources'::regclass and conname = 'run_sources_run_id_fkey') then
        alter table ignite_flow.run_sources add constraint run_sources_run_id_fkey foreign key (run_id) references ignite_flow.reconciliation_runs (id) on delete cascade;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.run_sources'::regclass and conname = 'run_sources_source_id_fkey') then
        alter table ignite_flow.run_sources add constraint run_sources_source_id_fkey foreign key (source_id) references ignite_flow.reconciliation_sources (id) on delete cascade;
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_pkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_run_id_fkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_run_id_fkey foreign key (run_id) references ignite_flow.reconciliation_runs (id) on delete cascade;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_invoice_document_id_fkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_invoice_document_id_fkey foreign key (invoice_document_id) references ignite_flow.documents (id) on delete set null;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_payment_document_id_fkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_payment_document_id_fkey foreign key (payment_document_id) references ignite_flow.documents (id) on delete set null;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_payment_source_id_fkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_payment_source_id_fkey foreign key (payment_source_id) references ignite_flow.reconciliation_sources (id) on delete set null;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_invoice_source_id_fkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_invoice_source_id_fkey foreign key (invoice_source_id) references ignite_flow.reconciliation_sources (id) on delete set null;
    end if;
    alter table ignite_flow.reconciliation_matches drop constraint if exists reconciliation_matches_outcome_check;
    alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_outcome_check check (outcome in ('matched', 'review', 'pending', 'unidentified', 'bank_charge', 'validated', 'not_in_registry', 'unusable', 'no_charge'));
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.reconciliation_matches'::regclass and conname = 'reconciliation_matches_superseded_by_fkey') then
        alter table ignite_flow.reconciliation_matches add constraint reconciliation_matches_superseded_by_fkey
            foreign key (superseded_by_run_id) references ignite_flow.reconciliation_runs (id);
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.mailbox_state'::regclass and conname = 'mailbox_state_pkey') then
        alter table ignite_flow.mailbox_state add constraint mailbox_state_pkey primary key (mailbox);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.flow_leases'::regclass and conname = 'flow_leases_pkey') then
        alter table ignite_flow.flow_leases add constraint flow_leases_pkey primary key (name);
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.processing_stats'::regclass and conname = 'processing_stats_pkey') then
        alter table ignite_flow.processing_stats add constraint processing_stats_pkey primary key (id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.processing_stats'::regclass and conname = 'processing_stats_document_id_fkey') then
        alter table ignite_flow.processing_stats add constraint processing_stats_document_id_fkey foreign key (document_id) references ignite_flow.documents (id) on delete cascade;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.processing_stats'::regclass and conname = 'processing_stats_product_check') then
        alter table ignite_flow.processing_stats add constraint processing_stats_product_check check (product in ('autopilot', 'chat', 'api'));
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.processing_stats'::regclass and conname = 'processing_stats_status_check') then
        alter table ignite_flow.processing_stats add constraint processing_stats_status_check check (status in ('ok', 'error'));
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.event_deliveries'::regclass and conname = 'event_deliveries_pkey') then
        alter table ignite_flow.event_deliveries add constraint event_deliveries_pkey primary key (event_id);
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.event_deliveries'::regclass and conname = 'event_deliveries_document_id_fkey') then
        alter table ignite_flow.event_deliveries add constraint event_deliveries_document_id_fkey foreign key (document_id) references ignite_flow.documents (id) on delete cascade;
    end if;
    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.event_deliveries'::regclass and conname = 'event_deliveries_status_check') then
        alter table ignite_flow.event_deliveries add constraint event_deliveries_status_check check (status in ('processing', 'completed', 'failed', 'dead_lettered'));
    end if;

    if not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.service_resources'::regclass and conname = 'service_resources_pkey') then
        alter table ignite_flow.service_resources add constraint service_resources_pkey primary key (service_name);
    end if;

    if to_regclass('ignite.extractions') is not null
       and not exists (select 1 from pg_constraint where conrelid = 'ignite_flow.extractions'::regclass and conname = 'extractions_ignite_extraction_fk') then
        alter table ignite_flow.extractions add constraint extractions_ignite_extraction_fk
            foreign key (ignite_extraction_id) references ignite.extractions (id) on delete set null;
    end if;
end $$;
