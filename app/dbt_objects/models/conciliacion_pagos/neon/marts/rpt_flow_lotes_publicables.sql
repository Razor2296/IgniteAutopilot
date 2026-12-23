-- The Azure consumer sees only completed runs that pass the duplicate control.
select r.id::text as run_id, r.finished_at, r.matched, r.review, r.pending, r.unidentified,
       coalesce((
           select jsonb_agg(jsonb_build_object(
               'outcome', m.outcome, 'score', m.score, 'invoice_number', m.invoice_number,
               'invoice_total', m.invoice_total::text, 'payment_amount', m.payment_amount::text,
               'foundry', m.details->'foundry', 'superseded_by_run_id', m.superseded_by_run_id
           ) order by m.id)
           from {{ source('ignite_flow', 'reconciliation_matches') }} m
           where m.run_id = r.id
       ), '[]'::jsonb) as outcomes,
       r.mirror_version
from {{ source('ignite_flow', 'reconciliation_runs') }} r
where r.azure_mirror_pending and r.report_ready and r.status = 'done' and not r.es_prueba
  and not exists (
      select 1
      from {{ source('ignite_flow', 'reconciliation_matches') }} m
      join {{ source('ignite_flow', 'reconciliation_runs') }} replacement on replacement.id = m.superseded_by_run_id
      where m.run_id = r.id and not replacement.report_ready
  )
  and not exists (
      select 1 from {{ ref('rpt_flow_duplicados_confirmados') }} d where r.id = any(d.run_ids)
  )
