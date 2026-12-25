{{ config(
    materialized='view',
    alias='stg_flow__extracciones'
) }}

select
    id as extraccion_id,
    document_id as documento_id,
    ignite_extraction_id,
    template as plantilla,
    doc_kind as tipo_documento,
    amount as monto,
    currency as moneda,
    doc_date as fecha_documento,
    counterparty as contraparte,
    doc_number as numero_documento,
    via,
    insights,
    created_at as extraido_en
from {{ source('ignite_flow', 'extractions') }}
