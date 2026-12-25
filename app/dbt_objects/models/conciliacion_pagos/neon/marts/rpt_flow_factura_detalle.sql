{{ config(
    materialized='view',
    alias='rpt_flow_factura_detalle'
) }}

-- Show the latest extraction under the original document and batch IDs.
with vigentes as (
    select * from {{ ref('int_flow_factura_versiones') }}
    where es_version_vigente
)
select
    v.documento_original_id as documento_id,
    v.lote_original_id as lote_id,
    v.factura_original as factura,
    linea.numero as renglon,
    linea.datos ->> 'Descripcion' as descripcion,
    linea.datos ->> 'Cantidad' as cantidad,
    linea.datos ->> 'Precio_Unitario' as precio_unitario,
    case when {{ campo_extraccion_presente("linea.datos ->> 'Importe_Individual'") }}
         then linea.datos ->> 'Importe_Individual' else linea.datos ->> 'Importe_Total' end as monto_individual,
    x.currency as moneda,
    v.documento_version_id as documento_extraccion_id,
    x.ignite_extraction_id,
    v.extraido_en,
    d.estado_negocio,
    d.motivo_estado_negocio
from vigentes v
join {{ source('ignite_flow', 'extractions') }} x on x.document_id = v.documento_version_id
join {{ ref('rpt_flow_documentos') }} d on d.documento_id = v.documento_original_id
cross join lateral jsonb_array_elements(x.rows) with ordinality as linea(datos, numero)
