-- Synthetic E2E diagnostics. Run against Neon after the test email has been processed.
-- Replace the invoice token with the synthetic fixture's invoice number.

-- 1. Intake document state and blob/Event Grid references.
select d.id, d.file_name, d.status, d.reject_reason, d.sha256, d.times_received,
       d.blob_container, d.blob_name, d.eventgrid_event_id, d.created_at, d.updated_at
from ignite_flow.documents d
where d.file_name ilike '%E2E-FAC-2026-00%'
order by d.created_at desc;

-- 2. Event Grid and Function state, retries, and end-to-end Function duration.
select e.event_id, d.file_name, e.status, e.attempt, e.error,
       e.received_at, e.completed_at,
       round(extract(epoch from (e.completed_at - e.received_at))::numeric, 2) as event_to_completion_seconds
from ignite_flow.event_deliveries e
join ignite_flow.documents d on d.id = e.document_id
where d.file_name ilike '%E2E-FAC-2026-00%'
order by e.received_at desc;

-- 3. Extracted business fields and Ignite API-reported processing duration.
select d.file_name, x.doc_kind, x.doc_number, x.doc_date, x.amount, x.currency, x.counterparty,
       x.foundry_status, x.foundry_agent, x.foundry_recommendation,
       s.service, s.provider, s.model, s.status, s.duration_ms, s.service_duration_ms, s.error, s.created_at
from ignite_flow.documents d
left join ignite_flow.extractions x on x.document_id = d.id
left join ignite_flow.processing_stats s on s.document_id = d.id and s.step = 'extract'
where d.file_name ilike '%E2E-FAC-2026-00%'
order by d.created_at desc, s.created_at desc;

-- 4. Reconciliation runs and their match decisions.
select r.id as run_id, r.batch_id, r.status, r.matched, r.review, r.pending, r.unidentified,
       r.started_at, r.finished_at,
       round(extract(epoch from (r.finished_at - r.started_at))::numeric, 2) as reconcile_seconds,
       m.outcome, m.score, m.invoice_number, m.invoice_total, m.payment_amount, m.payment_reference, m.reasons
from ignite_flow.reconciliation_runs r
left join ignite_flow.reconciliation_matches m on m.run_id = r.id
where r.batch_id in (
    select distinct batch_id from ignite_flow.documents where file_name ilike '%E2E-FAC-2026-00%'
)
order by r.started_at desc;

-- 5. Service configuration metadata. This contains resource identifiers/configuration, never secret values.
select service_name, resource_id, region, sku, configuration, updated_at
from ignite_flow.service_resources
where service_name in ('payment_ingestion_function', 'payment_blob_storage', 'payment_event_grid', 'payment_application_insights',
                       'foundry_reconciliation_agent')
order by service_name;

-- Run-level advisory audit. Matched advice does not open an owner review.
select r.id, r.started_at, r.start_mode, r.es_prueba, r.status, r.azure_mirror_pending,
       r.mirror_version, m.outcome, m.score, m.invoice_number,
       m.details->'foundry'->>'status' as foundry_status,
       m.details->'foundry'->>'agent' as foundry_agent,
       m.details->'foundry'->>'recommendation' as recommendation,
       m.details->'foundry'->>'confidence' as confidence
from ignite_flow.reconciliation_runs r
left join ignite_flow.reconciliation_matches m on m.run_id = r.id
where r.product = 'autopilot'
order by r.started_at desc, m.id
limit 100;
