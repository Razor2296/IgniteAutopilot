{{ config(
    materialized='view',
    alias='stg_flow__lotes'
) }}

select
    id as lote_id,
    origin as origen,
    product as producto,
    label as etiqueta,
    status as estado,
    created_at as creado_en,
    closed_at as cerrado_en
from {{ source('ignite_flow', 'batches') }}
