{{ config(
    materialized='view',
    alias='stg_flow__fuentes'
) }}

select
    id as fuente_id,
    kind as tipo,
    location as ubicacion,
    label as etiqueta,
    role as rol,
    enabled as activa
from {{ source('ignite_flow', 'reconciliation_sources') }}
