-- The latest reconciliation: extracted documents crossed with the ERP and the bank, in plain words
-- (English unless the project runs with report_language: es; resultado_codigo is the stable code).
select
    c.conciliado_en,
    case c.resultado
        when 'matched' then {{ rpt_text('Matched with the bank', 'Conciliada con el banco') }}
        when 'review' then {{ rpt_text('Review', 'Revisar') }}
        when 'pending' then {{ rpt_text('Pending payment', 'Pendiente de pago') }}
        when 'unidentified' then {{ rpt_text('Unidentified payment', 'Pago sin identificar') }}
        when 'bank_charge' then {{ rpt_text('Bank charge', 'Gasto bancario') }}
        when 'validated' then {{ rpt_text('Extracted invoice confirmed in the ERP', 'Factura extraída confirmada en el ERP') }}
        when 'not_in_registry' then {{ rpt_text('Extracted invoice NOT registered in the ERP', 'Factura extraída NO registrada en el ERP') }}
    end as resultado,
    c.resultado as resultado_codigo,
    c.puntaje,
    c.factura,
    c.total_factura,
    c.monto_pago,
    c.referencia_pago,
    c.motivos,
    df.archivo as factura_extraida,
    dp.archivo as pago_extraido,
    ff.etiqueta as fuente_factura,
    fp.etiqueta as fuente_pago,
    c.reporte_excel,
    c.cruce_id
from {{ ref('stg_flow__cruces') }} c
left join {{ ref('stg_flow__documentos') }} df on df.documento_id = c.documento_factura_id
left join {{ ref('stg_flow__documentos') }} dp on dp.documento_id = c.documento_pago_id
left join {{ ref('stg_flow__fuentes') }} ff on ff.fuente_id = c.fuente_factura_id
left join {{ ref('stg_flow__fuentes') }} fp on fp.fuente_id = c.fuente_pago_id
where c.es_ultima_corrida
