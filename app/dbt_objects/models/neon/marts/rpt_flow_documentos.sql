-- Every document in the flow: where it came from, what was extracted and whether Ignite API's RAG has it.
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
    x.numero_documento,
    x.contraparte,
    x.monto,
    x.moneda,
    x.fecha_documento,
    x.via,
    x.ignite_extraction_id is not null as en_rag_ignite,
    i.procesado_en as procesado_por_ignite_en,
    i.modelo as modelo_ignite
from {{ ref('stg_flow__documentos') }} d
left join {{ ref('stg_flow__extracciones') }} x on x.documento_id = d.documento_id
left join {{ ref('stg_flow__mensajes') }} m on m.mensaje_id = d.mensaje_id
left join {{ ref('stg_flow__lotes') }} l on l.lote_id = d.lote_id
left join {{ ref('stg_ignite__extracciones') }} i on i.ignite_extraction_id = x.ignite_extraction_id
