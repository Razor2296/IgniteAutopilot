{{ config(enabled=target.name == 'azure_mirror', tags=['invoice_integrity']) }}

-- Check all snapshots, including historical and test rows. Missing IDs are optional.
select r.run_id as entity_id, 'outcome_link' as issue
from {{ source('mirror', 'reconciliation_runs') }} r
cross apply openjson(r.outcomes) with (
    extraction_id nvarchar(max), superseded_by_run_id nvarchar(max)
) o
left join {{ source('mirror', 'invoice_extractions') }} h on h.extraction_id = try_convert(uniqueidentifier, o.extraction_id)
left join {{ source('mirror', 'reconciliation_runs') }} s on s.run_id = try_convert(uniqueidentifier, o.superseded_by_run_id)
where (o.extraction_id is not null and (h.extraction_id is null or len(o.extraction_id) <> 36))
   or (o.superseded_by_run_id is not null and (s.run_id is null or s.run_id = r.run_id
       or s.is_test <> r.is_test or len(o.superseded_by_run_id) <> 36))
union all
select coalesce(h.extraction_id, i.extraction_id), 'item_link'
from {{ source('mirror', 'invoice_extractions') }} h
full join (
    select extraction_id, min(item_number) as first_item, max(item_number) as last_item,
           count_big(*) as qty, count_big(distinct item_number) as distinct_qty
    from {{ source('mirror', 'invoice_extraction_items') }}
    group by extraction_id
) i on i.extraction_id = h.extraction_id
where h.extraction_id is null or i.first_item <> 1 or i.last_item <> i.qty or i.qty <> i.distinct_qty
   -- Only these projections replace the stored lines. Other modes retain prior items.
   or (json_value(h.payload, '$.item_projection') in ('projected_items', 'empty_items') and
       coalesce(try_convert(bigint, json_value(h.payload, '$.item_count')), -1) <> coalesce(i.qty, 0))
