{{ config(
    materialized='view',
    alias='int_flow_mirror_outcomes'
) }}

-- Shared allowlist for live and test publication. One extraction per document.
select r.id as run_id,
       coalesce((
           select jsonb_agg(jsonb_build_object(
               'extraction_id', x.ignite_extraction_id,
               'outcome', m.outcome, 'score', m.score, 'invoice_number', m.invoice_number,
               'invoice_total', m.invoice_total::text, 'payment_amount', m.payment_amount::text,
               'foundry', m.details->'foundry', 'superseded_by_run_id', m.superseded_by_run_id
           ) || case when m.details ->> 'legacy_scope' = 'synthetic_e2e'
                     then jsonb_build_object('is_test', true) else '{}'::jsonb end order by m.id)
           from {{ source('ignite_flow', 'reconciliation_matches') }} m
           left join {{ source('ignite_flow', 'extractions') }} x on x.document_id = m.invoice_document_id
           where m.run_id = r.id
       ), '[]'::jsonb) as outcomes
from {{ source('ignite_flow', 'reconciliation_runs') }} r
where r.status = 'done' and r.report_ready
