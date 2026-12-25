{{ config(
    materialized='view',
    alias='int_flow_publication_dependencies'
) }}

-- Only approved operational corrections can invalidate earlier operational snapshots.
select distinct replacement.id::text as run_id, prior.id::text as prior_id
from {{ source('ignite_flow', 'reconciliation_matches') }} m
join {{ source('ignite_flow', 'reconciliation_runs') }} prior on prior.id = m.run_id
join {{ source('ignite_flow', 'reconciliation_runs') }} replacement on replacement.id = m.superseded_by_run_id
where not prior.es_prueba and not replacement.es_prueba
  and prior.status = 'done' and replacement.status = 'done'
  and prior.report_ready and replacement.report_ready and prior.id <> replacement.id
