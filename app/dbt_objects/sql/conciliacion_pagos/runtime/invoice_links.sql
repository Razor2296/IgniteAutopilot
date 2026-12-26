-- Resolve each saved invoice independently. Never replace an explicit ID with a number match.
with identified as (
    select i.ordinal, nullif(i.entry->>'invoice_number', '') as number,
           coalesce(nullif(i.entry->>'ignite_extraction_id', ''), x.ignite_extraction_id::text) as ref
    from inputs i
    left join ignite_flow.documents d on d.sha256 = nullif(i.entry->>'sha256', '')
    left join ignite_flow.extractions x on x.document_id = d.id and x.doc_kind = 'factura'
), missing as (
    select number from identified where number is not null
    group by number having count(*) = 1 and count(ref) = 0
), candidates as (
    select m.number, x.ignite_extraction_id::text as ref
    from missing m join ignite_flow.extractions x on x.doc_number = m.number
    where x.doc_kind = 'factura' and x.ignite_extraction_id is not null
    union
    -- The dbt projection reads Ignite directly, even before scheduled flow adoption.
    select m.number, i.extraction_id::text
    from missing m join {{ runtime_view(item_export) }} i on i.fields->>'Numero_Factura' = m.number
), unique_numbers as (
    select number, min(ref) as ref from candidates group by number having count(*) = 1
)
select i.ordinal, coalesce(i.ref, u.ref) as ref
from identified i left join unique_numbers u using (number)
