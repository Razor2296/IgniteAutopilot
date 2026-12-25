{{ config(
    materialized='view',
    alias='rpt_flow_archivos'
) }}

-- Every file the flow received: metadata (extension, media category, MIME type, size in MB, SHA-256), how many times the
-- same file arrived again (a repeat is never extracted twice) and what processing it cost (calls, errors, tokens, time).
with costo as (
    select
        documento_id,
        count(*) as llamadas,
        count(*) filter (where estado = 'error') as errores,
        sum(tokens_entrada) as tokens_entrada,
        sum(tokens_salida) as tokens_salida,
        sum(tokens_total) as tokens_total,
        sum(duracion_ms) as duracion_total_ms,
        string_agg(distinct servicio, ', ') as servicios,
        string_agg(distinct nullif(modelo, ''), ', ') as modelos
    from {{ ref('stg_flow__estadisticas') }}
    group by documento_id
)

select
    d.archivo,
    d.extension,
    d.categoria_medio,
    d.mime_type,
    d.peso_mb,
    d.size_bytes,
    d.sha256,
    d.origen,
    d.producto,
    d.estado,
    d.motivo_rechazo,
    d.veces_recibido,
    d.veces_recibido - 1 as duplicados_evitados,
    d.recibido_en as primera_recepcion,
    d.ultima_recepcion,
    coalesce(c.llamadas, 0) as llamadas,
    coalesce(c.errores, 0) as errores,
    c.tokens_entrada,
    c.tokens_salida,
    c.tokens_total,
    c.duracion_total_ms,
    c.servicios,
    c.modelos,
    d.documento_id
from {{ ref('stg_flow__documentos') }} d
left join costo c on c.documento_id = d.documento_id
