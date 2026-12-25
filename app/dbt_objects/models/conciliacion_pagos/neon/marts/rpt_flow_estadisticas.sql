{{ config(
    materialized='view',
    alias='rpt_flow_estadisticas'
) }}

-- Processing statistics per day, service, provider, model and step: calls, errors, documents, tokens in/out/total and
-- durations (average, p95, max, total). Key: (dia, servicio, proveedor, modelo, paso).
select
    dia,
    servicio,
    proveedor,
    modelo,
    paso,
    count(*) as llamadas,
    count(*) filter (where estado = 'error') as errores,
    count(distinct documento_id) as documentos,
    coalesce(sum(tokens_entrada), 0) as tokens_entrada,
    coalesce(sum(tokens_salida), 0) as tokens_salida,
    coalesce(sum(tokens_total), 0) as tokens_total,
    round(avg(duracion_ms)) as duracion_promedio_ms,
    round(cast(percentile_cont(0.95) within group (order by duracion_ms) as numeric)) as duracion_p95_ms,
    max(duracion_ms) as duracion_maxima_ms,
    round(sum(duracion_ms) / 1000.0, 1) as duracion_total_s,
    round(avg(duracion_servicio_ms)) as duracion_servicio_promedio_ms
from {{ ref('stg_flow__estadisticas') }}
group by dia, servicio, proveedor, modelo, paso
