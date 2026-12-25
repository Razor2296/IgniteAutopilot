{{ config(
    materialized='view',
    alias='stg_flow__estadisticas'
) }}

-- One row per Ignite API / Gemini call made for a flow document (written by Ignite Autopilot): tokens in/out/total,
-- the duration Autopilot measured (duracion_ms) and the one the service reported (duracion_servicio_ms).
select
    id as estadistica_id,
    document_id as documento_id,
    product as producto,
    step as paso,
    service as servicio,
    provider as proveedor,
    model as modelo,
    status as estado,
    input_tokens as tokens_entrada,
    output_tokens as tokens_salida,
    total_tokens as tokens_total,
    duration_ms as duracion_ms,
    service_duration_ms as duracion_servicio_ms,
    error,
    created_at as registrado_en,
    cast(created_at as date) as dia
from {{ source('ignite_flow', 'processing_stats') }}
