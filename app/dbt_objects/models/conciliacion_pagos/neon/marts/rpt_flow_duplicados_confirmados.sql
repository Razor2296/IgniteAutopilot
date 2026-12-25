{{ config(
    materialized='view',
    alias='rpt_flow_duplicados_confirmados'
) }}

-- A failure identifies every completed run that contains the repeated item.
with confirmed as (
    select m.run_id, m.invoice_identity, m.payment_identity, m.invoice_document_id,
           case when issuer.tax_id is not null and trim(m.invoice_number) <> ''
                then md5(jsonb_build_array(issuer.tax_id, lower(trim(m.invoice_number)))::text) end as invoice_business_key,
           case when x.doc_kind = 'comprobante_pago' and jsonb_array_length(x.rows) = 1
                then m.payment_document_id end as receipt_id
    from {{ source('ignite_flow', 'reconciliation_matches') }} m
    join {{ source('ignite_flow', 'reconciliation_runs') }} r on r.id = m.run_id
    left join {{ source('ignite_flow', 'extractions') }} x on x.document_id = m.payment_document_id
    left join {{ source('ignite_flow', 'extractions') }} invoice on invoice.document_id = m.invoice_document_id
    left join lateral (
        select lower(trim(line ->> 'RFC_Emisor')) as tax_id
        from jsonb_array_elements(invoice.rows) as line
        where lower(trim(line ->> 'RFC_Emisor')) ~ '^[a-z0-9]*[0-9][a-z0-9]*$'
        limit 1
    ) issuer on true
    where m.outcome = 'matched' and r.status = 'done' and not r.es_prueba and m.superseded_by_run_id is null
),
items as (
    select run_id, 'invoice' as item_type, invoice_identity as identity from confirmed
    union all
    select run_id, 'payment', payment_identity from confirmed
    union all
    select run_id, 'invoice_document', invoice_document_id::text from confirmed
    union all
    select run_id, 'invoice_business', invoice_business_key from confirmed
    union all
    select run_id, 'payment_receipt', receipt_id::text from confirmed
)
select item_type, identity, count(*) as matches, array_agg(distinct run_id order by run_id) as run_ids
from items
where identity is not null
group by item_type, identity
having count(*) > 1
