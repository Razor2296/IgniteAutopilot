-- The latest reconciliation: extracted documents crossed with the ERP and the bank, in plain words.
select
    c.conciliado_en,
    case c.resultado
        when 'matched' then 'Conciliada con el banco'
        when 'review' then 'Revisar'
        when 'pending' then 'Pendiente de pago'
        when 'unidentified' then 'Pago sin identificar'
        when 'validated' then 'Factura extraída confirmada en el ERP'
        when 'not_in_registry' then 'Factura extraída NO registrada en el ERP'
    end as resultado,
    c.resultado as resultado_codigo,
    c.factura,
    c.total_factura,
    c.monto_pago,
    c.referencia_pago,
    c.motivos,
    df.archivo as factura_extraida,
    dp.archivo as pago_extraido,
    ff.etiqueta as fuente_factura,
    fp.etiqueta as fuente_pago,
    c.reporte_excel
from {{ ref('stg_flow__cruces') }} c
left join {{ ref('stg_flow__documentos') }} df on df.documento_id = c.documento_factura_id
left join {{ ref('stg_flow__documentos') }} dp on dp.documento_id = c.documento_pago_id
left join {{ ref('stg_flow__fuentes') }} ff on ff.fuente_id = c.fuente_factura_id
left join {{ ref('stg_flow__fuentes') }} fp on fp.fuente_id = c.fuente_pago_id
where c.es_ultima_corrida
