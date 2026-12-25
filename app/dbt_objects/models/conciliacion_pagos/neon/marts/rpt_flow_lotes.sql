{{ config(
    materialized='view',
    alias='rpt_flow_lotes'
) }}

-- Each batch with what happened to its mail and documents (what Ignite Chat reports in phase 2).
with documentos as (
    select lote_id,
           count(*) as documentos,
           count(*) filter (where estado = 'extracted') as extraidos,
           count(*) filter (where estado = 'reconciled') as conciliados,
           count(*) filter (where estado = 'rejected') as rechazados,
           count(*) filter (where estado = 'failed') as con_error
    from {{ ref('stg_flow__documentos') }}
    group by lote_id
),
mensajes as (
    select lote_id,
           count(*) as correos,
           count(*) filter (where estado = 'rejected') as correos_rechazados,
           string_agg(distinct motivo_rechazo, ', ') as motivos_rechazo
    from {{ ref('stg_flow__mensajes') }}
    group by lote_id
)
select
    l.lote_id, l.etiqueta, l.origen, l.producto, l.estado, l.creado_en,
    coalesce(m.correos, 0) as correos,
    coalesce(m.correos_rechazados, 0) as correos_rechazados,
    m.motivos_rechazo,
    coalesce(d.documentos, 0) as documentos,
    coalesce(d.extraidos, 0) as extraidos,
    coalesce(d.conciliados, 0) as conciliados,
    coalesce(d.rechazados, 0) as documentos_rechazados,
    coalesce(d.con_error, 0) as con_error
from {{ ref('stg_flow__lotes') }} l
left join documentos d on d.lote_id = l.lote_id
left join mensajes m on m.lote_id = l.lote_id
