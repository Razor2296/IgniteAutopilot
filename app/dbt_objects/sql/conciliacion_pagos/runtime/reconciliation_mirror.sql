-- name: publish_invoice_extractions
with target as (
    select id, case when es_prueba then summary::jsonb->'invoice_inputs' end as inputs
    from ignite_flow.reconciliation_runs
    where id = %s::uuid and product = 'autopilot' and status = 'done' and report_ready
), inputs as (
    select entry
    from target t
    cross join lateral jsonb_array_elements(
        case when jsonb_typeof(t.inputs) = 'array' then t.inputs else '[]'::jsonb end
    ) entry
), unresolved as (
    select entry->>'invoice_number' as number from inputs
    where nullif(entry->>'ignite_extraction_id', '') is null
      and not exists (
          select 1 from ignite_flow.documents d
          join ignite_flow.extractions x on x.document_id = d.id
          where d.sha256 = entry->>'sha256' and x.ignite_extraction_id is not null
      )
    union
    select m.invoice_number from target t
    join ignite_flow.reconciliation_matches m on m.run_id = t.id
    where m.invoice_document_id is null and nullif(m.details->>'ignite_extraction_id', '') is null
), linked as (
    select x.ignite_extraction_id::text as ref
    from target t join ignite_flow.reconciliation_matches m on m.run_id = t.id
    join ignite_flow.extractions x on x.document_id = m.invoice_document_id
    union
    select m.details->>'ignite_extraction_id'
    from target t join ignite_flow.reconciliation_matches m on m.run_id = t.id
    union
    select entry->>'ignite_extraction_id' from inputs
    union
    select x.ignite_extraction_id::text
    from inputs
    join ignite_flow.documents d on d.sha256 = entry->>'sha256'
    join ignite_flow.extractions x on x.document_id = d.id
    where nullif(entry->>'sha256', '') is not null
    union
    -- A number alone cannot choose between suppliers or versions.
    select min(x.ignite_extraction_id::text)
    from unresolved u
    join ignite_flow.extractions x on x.doc_number = u.number
    where nullif(u.number, '') is not null and x.doc_kind = 'factura'
      and x.ignite_extraction_id is not null
    group by u.number
    having count(distinct x.ignite_extraction_id) = 1
), invoices as (
    select e.extraction_id, e.payload from {{ runtime_view(invoice_export) }} e
    join linked on linked.ref = e.extraction_id::text
), items as (
    select i.* from {{ runtime_view(item_export) }} i
    join invoices e on e.extraction_id = i.extraction_id
), counts as (
    select extraction_id, count(*) as item_count from items group by extraction_id
)
select jsonb_build_object(
    'extractions', (select jsonb_agg(e.payload::jsonb || jsonb_build_object('item_count', coalesce(c.item_count, 0))
                                    order by e.extraction_id)
                    from invoices e left join counts c using (extraction_id)),
    'items', (select coalesce(jsonb_agg(to_jsonb(i) order by i.extraction_id, i.item_number), '[]'::jsonb)
              from items i)
)::text as payload where exists (select 1 from invoices)

-- name: test_snapshot
select r.id::text as id, coalesce(r.finished_at, r.started_at) as finished_at,
       r.matched, r.review, r.pending, r.unidentified, r.mirror_version,
       p.outcomes
from ignite_flow.reconciliation_runs r
join {{ runtime_view(mirror_outcomes) }} p on p.run_id = r.id
where r.id = %(id)s::uuid and r.es_prueba
order by r.finished_at, r.id limit 1

-- name: acknowledge_test
update ignite_flow.reconciliation_runs set azure_mirror_pending = false
where id = %s and es_prueba and mirror_version = %s

-- name: operational_snapshot
-- UNION terminates even for a cycle. Do not publish a partial correction if any
-- pending ancestor fails the same duplicate/readiness checks as the target.
with recursive family(run_id) as (
    select run_id from {{ runtime_view(publishable_runs) }} where run_id = %s
    union
    select d.prior_id from family f
    join {{ runtime_view(publication_dependencies) }} d on d.run_id = f.run_id
), required as (
    select f.run_id from family f
    join ignite_flow.reconciliation_runs r on r.id = f.run_id::uuid
    where r.azure_mirror_pending
), eligible as (
    select p.* from required join {{ runtime_view(publishable_runs) }} p using (run_id)
)
select run_id as id, finished_at, matched, review, pending, unidentified, outcomes, mirror_version
from eligible
where (select count(*) from required) = (select count(*) from eligible)
order by run_id

-- name: acknowledge_snapshot
update ignite_flow.reconciliation_runs r set azure_mirror_pending = false
from {{ runtime_view(publishable_runs) }} pending
where r.id = %s and pending.run_id = r.id::text and r.mirror_version = %s and pending.outcomes = %s
