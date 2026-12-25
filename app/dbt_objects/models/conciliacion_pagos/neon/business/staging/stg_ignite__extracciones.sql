{{ config(
    materialized='view',
    alias='stg_ignite__extracciones'
) }}

-- Ignite API's own record of each extraction (its RAG); file_name is Ignite API's temporary upload name.
select
    id as ignite_extraction_id,
    created_at as procesado_en,
    template_used as plantilla_ignite,
    file_type as tipo_archivo,
    file_size_bytes,
    llm_provider,
    model_used as modelo,
    duration_seconds as duracion_segundos,
    total_tokens
from {{ source('ignite', 'extractions') }}
