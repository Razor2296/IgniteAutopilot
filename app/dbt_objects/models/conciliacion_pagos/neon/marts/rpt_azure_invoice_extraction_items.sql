{{ config(
    materialized='view',
    alias='rpt_azure_invoice_extraction_items'
) }}

with recursive nodes as (
    select extraction_id, array[]::bigint[] as ordinal_path,
           payload::jsonb -> 'extracted_info' as node
    from {{ ref('rpt_azure_invoice_extractions') }}
    where payload::jsonb ->> 'item_projection' = 'projected_items'

    union all

    select n.extraction_id, n.ordinal_path || children.ordinal, children.node
    from nodes n
    cross join lateral (
        select a.ordinality as ordinal, a.value as node
        from jsonb_array_elements(
            case when jsonb_typeof(n.node) = 'array' then n.node else '[]'::jsonb end
        ) with ordinality as a

        union all

        select row_number() over (
                   order by coalesce(nullif(regexp_replace(e.key, '[^0-9]', '', 'g'), '')::numeric, 0), e.key
               ), e.value
        from jsonb_each(
            case when jsonb_typeof(n.node) = 'object' then n.node else '{}'::jsonb end
        ) e
        where not exists (
            select 1 from jsonb_each(
                case when jsonb_typeof(n.node) = 'object' then n.node else '{}'::jsonb end
            ) field
            where lower(field.key) not like 'row%' or jsonb_typeof(field.value) <> 'object'
        )
    ) children
), field_rows as (
    select n.extraction_id, n.ordinal_path,
           jsonb_object_agg(e.key,
               case when jsonb_typeof(e.value) = 'object'
                    then coalesce(e.value -> 'value', e.value -> 'valor', '""'::jsonb)
                    else e.value end
           ) as fields
    from nodes n
    cross join lateral jsonb_each(
        case
            when jsonb_typeof(n.node) <> 'object' then '{}'::jsonb
            when jsonb_typeof(n.node -> 'fields') = 'object' then n.node -> 'fields'
            else n.node
        end
    ) e
    where not exists (
        select 1 from nodes child
        where child.extraction_id = n.extraction_id
          and child.ordinal_path[1:cardinality(n.ordinal_path)] = n.ordinal_path
          and cardinality(child.ordinal_path) = cardinality(n.ordinal_path) + 1
    )
    group by n.extraction_id, n.ordinal_path
)
select extraction_id,
       row_number() over (partition by extraction_id order by ordinal_path) as item_number,
       fields
from field_rows
