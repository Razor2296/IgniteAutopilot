{{ config(
    materialized='view',
    alias='rpt_flow_documentos'
) }}

-- Show the current invoice extraction with the original intake metadata.
with resultados as (
    select documento_factura_id as documento_id, estado_negocio, motivo_estado_negocio, conciliado_en, cruce_id
    from {{ ref('rpt_flow_cruce_erp') }}
    where documento_factura_id is not null
    union all
    select documento_pago_id, estado_negocio, motivo_estado_negocio, conciliado_en, cruce_id
    from {{ ref('rpt_flow_cruce_erp') }}
    where documento_pago_id is not null
),
resultado_documento as (
    select distinct on (documento_id) documento_id, motivo_estado_negocio
    from resultados
    order by documento_id, conciliado_en desc,
        case estado_negocio when 'rejected' then 1 when 'review' then 2
            when 'conciliated' then 3 else 4 end,
        cruce_id
),
documentos as (
select
    d.documento_id,
    d.archivo,
    d.origen,
    d.producto,
    d.estado,
    d.motivo_rechazo,
    d.recibido_en,
    m.remitente,
    m.asunto,
    l.etiqueta as lote,
    x.tipo_documento,
    coalesce(vigente.factura_original, x.numero_documento) as numero_documento,
    x.contraparte,
    x.monto,
    x.moneda,
    x.fecha_documento,
    x.via,
    x.ignite_extraction_id is not null as en_rag_ignite,
    i.procesado_en as procesado_por_ignite_en,
    i.modelo as modelo_ignite,
    case
        when d.estado = 'rejected' or q.motivo_calidad = 'invalid_extraction' then 'invalid_extraction'
        when q.motivo_calidad is not null then q.motivo_calidad
        when r.motivo_estado_negocio is not null then r.motivo_estado_negocio
        else 'awaiting_processing'
    end as motivo_estado_negocio
from {{ ref('stg_flow__documentos') }} d
left join {{ ref('int_flow_factura_versiones') }} original on original.documento_version_id = d.documento_id
left join {{ ref('int_flow_factura_versiones') }} vigente
    on vigente.documento_original_id = d.documento_id and vigente.es_version_vigente
left join {{ ref('stg_flow__extracciones') }} x
    on x.documento_id = coalesce(vigente.documento_version_id, d.documento_id)
left join {{ ref('stg_flow__mensajes') }} m on m.mensaje_id = d.mensaje_id
left join {{ ref('stg_flow__lotes') }} l on l.lote_id = d.lote_id
left join {{ ref('stg_ignite__extracciones') }} i on i.ignite_extraction_id = x.ignite_extraction_id
left join {{ ref('int_flow_calidad_extraccion') }} q on q.document_id = x.documento_id
left join resultado_documento r on r.documento_id = d.documento_id
where original.documento_original_id is null or original.documento_original_id = d.documento_id
)
select documentos.*, {{ estado_negocio('motivo_estado_negocio') }} as estado_negocio
from documentos
