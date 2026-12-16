-- Legacy decisions retain their original evidence. Never synthesize a second vote.
with proposals as (
    select id, batch_id, status, report_ready, azure_mirror_pending, es_prueba,
           start_mode, initiated_by, approval_log,
           count(*) filter (where status='waiting' and not es_prueba) over (partition by batch_id) as open_count
    from {{ source('ignite_flow', 'reconciliation_runs') }}
    where product='autopilot' and (
        (not es_prueba and owner_proposal is not null)
        or (case when es_prueba then nullif(summary,'')::jsonb ? 'approval_call' else false end)
    )
)
select id from proposals
where (not es_prueba and batch_id is not null and open_count > 1)
   or (status in ('failed','waiting') and (report_ready or azure_mirror_pending))
   or (start_mode is not null and (
       start_mode not in ('scheduled','manual') or nullif(btrim(initiated_by),'') is null
       or (not es_prueba and batch_id is null)
       or (status = 'done' and (not report_ready or approval_log #>> '{first,person}' is null
           or approval_log #>> '{final,person}' is null
           or approval_log #>> '{first,person}' = approval_log #>> '{final,person}'
           or approval_log #>> '{first,level}' is distinct from approval_log #>> '{final,level}'
           or approval_log #>> '{first,decision}' is distinct from 'approve'
           or approval_log #>> '{final,decision}' is distinct from 'approve'))
       or (status = 'failed' and approval_log #>> '{final,decision}' is distinct from 'reject')
       or (status = 'waiting' and approval_log ? 'final')
       or (approval_log ? 'first' and nullif(btrim(approval_log #>> '{first,reason}'),'') is null)
       or (approval_log ? 'final' and nullif(btrim(approval_log #>> '{final,reason}'),'') is null)
   ))
