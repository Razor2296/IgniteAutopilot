{{ config(tags=['invoice_integrity']) }}

-- Check completed snapshots even when the publication queue is empty.
with expected as (
    select m.run_id, row_number() over (partition by m.run_id order by m.id) as ordinal,
           m.details->'foundry' as foundry, x.ignite_extraction_id, m.superseded_by_run_id,
           coalesce(m.details->>'legacy_scope' = 'synthetic_e2e', false) as synthetic
    from {{ source('ignite_flow', 'reconciliation_matches') }} m
    join {{ source('ignite_flow', 'reconciliation_runs') }} r on r.id = m.run_id
    left join {{ source('ignite_flow', 'extractions') }} x on x.document_id = m.invoice_document_id
    where r.report_ready and r.status = 'done'
), actual as (
    select p.run_id, j.ordinal, j.item
    from {{ ref('int_flow_mirror_outcomes') }} p
    cross join lateral jsonb_array_elements(p.outcomes) with ordinality j(item, ordinal)
)
select coalesce(e.run_id, a.run_id) as run_id
from expected e full join actual a using (run_id, ordinal)
where e.run_id is null or a.run_id is null
   or coalesce(a.item->'is_test', 'false'::jsonb) is distinct from to_jsonb(e.synthetic)
   or a.item->'foundry' is distinct from coalesce(e.foundry, 'null'::jsonb)
   or a.item->'extraction_id' is distinct from coalesce(to_jsonb(e.ignite_extraction_id), 'null'::jsonb)
   or a.item->'superseded_by_run_id' is distinct from coalesce(to_jsonb(e.superseded_by_run_id), 'null'::jsonb)
union all
select m.run_id
from {{ source('ignite_flow', 'reconciliation_matches') }} m
join {{ source('ignite_flow', 'reconciliation_runs') }} r on r.id = m.run_id
left join {{ source('ignite_flow', 'reconciliation_runs') }} s on s.id = m.superseded_by_run_id
where m.superseded_by_run_id is not null
  and (s.id is null or s.id = r.id or s.es_prueba is distinct from r.es_prueba)
union all
select v.run_id::uuid
from {{ ref('rpt_flow_lotes_publicables') }} v
left join {{ ref('int_flow_mirror_outcomes') }} p on p.run_id = v.run_id::uuid
where p.run_id is null or v.outcomes is distinct from p.outcomes
