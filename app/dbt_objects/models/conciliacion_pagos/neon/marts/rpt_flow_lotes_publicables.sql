{{ config(
    materialized='view',
    alias='rpt_flow_lotes_publicables'
) }}

-- The Azure consumer sees only completed runs that pass the duplicate control.
select r.id::text as run_id, r.finished_at, r.matched, r.review, r.pending, r.unidentified,
       p.outcomes,
       r.mirror_version
from {{ source('ignite_flow', 'reconciliation_runs') }} r
join {{ ref('int_flow_mirror_outcomes') }} p on p.run_id = r.id
where r.azure_mirror_pending and not r.es_prueba
  and not exists (
      select 1
      from {{ source('ignite_flow', 'reconciliation_matches') }} m
      join {{ source('ignite_flow', 'reconciliation_runs') }} replacement on replacement.id = m.superseded_by_run_id
      where m.run_id = r.id and not replacement.report_ready
  )
  and not exists (
      select 1 from {{ ref('rpt_flow_duplicados_confirmados') }} d where r.id = any(d.run_ids)
  )
