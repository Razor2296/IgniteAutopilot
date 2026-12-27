{{ config(
    materialized='view',
    alias='rpt_flow_duplicados_confirmados'
) }}

-- A failure identifies every completed run that contains the repeated item.
with confirmed as (
    select m.run_id, m.invoice_identity, m.payment_identity, m.invoice_document_id,
           case when m.invoice_source_id is not null and m.payment_source_id is not null
                     and upper(trim(m.invoice_number)) not in ('', 'NO_ENCONTRADO', 'N/A', '-')
                     and upper(trim(m.payment_reference)) not in ('', 'NO_ENCONTRADO', 'N/A', '-')
                     and m.payment_amount > 0
                then md5(jsonb_build_array(m.invoice_source_id, m.payment_source_id,
                     lower(trim(m.invoice_number)), lower(trim(m.payment_reference)),
                     m.payment_amount)::text) end as source_pair,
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
      and coalesce(m.details->>'legacy_scope', '') <> 'synthetic_e2e'
),
legacy_pairs as (
    -- Repeated ERP snapshots alone do not prove a duplicate payment.
    select source_pair from confirmed
    where source_pair is not null
    group by source_pair
    having count(*) > 1 and count(invoice_document_id) > 0
       and bool_or(invoice_identity is null and payment_identity is null)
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
    union all
    select run_id, 'legacy_source_pair', source_pair from confirmed join legacy_pairs using (source_pair)
)
select item_type, identity, count(*) as matches, array_agg(distinct run_id order by run_id) as run_ids
from items
where identity is not null
group by item_type, identity
having count(*) > 1
