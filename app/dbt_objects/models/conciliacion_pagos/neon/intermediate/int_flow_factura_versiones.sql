{{ config(
    materialized='view',
    alias='int_flow_factura_versiones'
) }}

-- Retain the original document identity and publish the latest extraction for each supplier invoice.
with facturas as (
    select
        x.document_id,
        d.batch_id,
        x.doc_number,
        d.created_at,
        coalesce(e.created_at, x.created_at) as extraido_en,
        md5(jsonb_build_array(x.ignite_extraction_id, x.rows)::text) as extraction_revision,
        regexp_replace(upper(x.doc_number), '[^A-Z0-9]', '', 'g') as numero_normalizado,
        regexp_replace(upper(btrim(x.counterparty)), '[[:space:][:punct:]]+', '', 'g') as emisor_normalizado
    from {{ source('ignite_flow', 'extractions') }} x
    join {{ source('ignite_flow', 'documents') }} d on d.id = x.document_id
    left join {{ source('ignite', 'extractions') }} e on e.id = x.ignite_extraction_id
    where x.doc_kind = 'factura'
),
identidades as (
    select *,
        first_value(document_id) over identidad as documento_original_id,
        first_value(batch_id) over identidad as lote_original_id,
        first_value(doc_number) over identidad as factura_original
    from facturas
    window identidad as (
        partition by numero_normalizado, emisor_normalizado,
            case when coalesce(numero_normalizado, '') in ('', 'NOENCONTRADO')
                   or coalesce(emisor_normalizado, '') in ('', 'NOENCONTRADO')
                 then document_id end
        order by created_at, document_id
    )
)
select
    document_id as documento_version_id,
    documento_original_id,
    lote_original_id,
    factura_original,
    extraido_en,
    row_number() over (
        partition by documento_original_id
        order by extraido_en desc nulls last, created_at desc, document_id desc
    ) = 1 as es_version_vigente,
    extraction_revision
from identidades
