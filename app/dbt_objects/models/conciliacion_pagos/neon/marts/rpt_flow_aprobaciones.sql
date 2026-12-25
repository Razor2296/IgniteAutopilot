{{ config(
    materialized='view',
    alias='rpt_flow_aprobaciones'
) }}

-- One row per live human proposal. Technical waits and practice runs use separate paths.
select
    r.id as corrida_id,
    r.batch_id as lote_id,
    b.origin as origen,
    r.started_at,
    r.finished_at,
    r.start_mode,
    r.initiated_by,
    r.status,
    case
        when r.status = 'waiting' and r.approval_log ? 'first' then 'awaiting_confirmation'
        when r.status = 'waiting' then 'awaiting_approval'
        when r.status = 'done' then 'proposal_approved'
        when r.owner_proposal->>'owner_decision' = 'reject' then 'proposal_rejected'
        else 'processing_failed'
    end as approval_stage,
    r.approval_log #>> '{first,alias}' as first_approver,
    r.approval_log #>> '{first,level}' as approval_level,
    (r.approval_log #>> '{first,at}')::timestamptz as first_approved_at,
    coalesce(r.approval_log #>> '{final,alias}', r.owner_proposal->>'owner_actor') as decided_by,
    coalesce(r.approval_log #>> '{final,at}', r.owner_proposal->>'decided_at')::timestamptz as decided_at,
    r.report_ready,
    r.azure_mirror_pending
from {{ source('ignite_flow', 'reconciliation_runs') }} r
left join {{ source('ignite_flow', 'batches') }} b on b.id = r.batch_id
where r.product = 'autopilot' and not r.es_prueba
  and r.owner_proposal is not null and r.owner_proposal->>'approval_call' is not null
