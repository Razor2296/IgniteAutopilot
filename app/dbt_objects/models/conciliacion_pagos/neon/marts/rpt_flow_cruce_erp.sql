{{ config(
    materialized='view',
    alias='rpt_flow_cruce_erp'
) }}

-- The latest completed reconciliation per invoice or payment, in plain words
-- (English unless the project runs with report_language: es; resultado_codigo is the stable code).
with cruces as (
    select
        c.*,
        c.resultado as resultado_codigo,
        coalesce(v.documento_original_id, c.documento_factura_id) as documento_factura_original_id,
        v.factura_original,
        m.details->>'invoice_revision' as evaluated_revision,
        coalesce(m.details->>'validated_outcome' = 'true', false) as validated_outcome,
        case
            when c.documento_factura_id is not null then
                jsonb_build_array('invoice_document', coalesce(v.documento_original_id, c.documento_factura_id))
            when c.fuente_factura_id is not null and trim(c.factura) <> '' then
                jsonb_build_array('invoice_source', c.fuente_factura_id, upper(trim(c.factura)))
            when c.documento_pago_id is not null then
                jsonb_build_array('payment_document', c.documento_pago_id)
            when c.fuente_pago_id is not null and trim(c.referencia_pago) <> '' then
                jsonb_build_array('payment_source', c.fuente_pago_id, upper(trim(c.referencia_pago)), c.monto_pago)
            else jsonb_build_array('outcome', c.cruce_id)
        end as clave_negocio,
        r.finished_at
    from {{ ref('stg_flow__cruces') }} c
    join {{ source('ignite_flow', 'reconciliation_runs') }} r on r.id = c.corrida_id
    join {{ source('ignite_flow', 'reconciliation_matches') }} m on m.id = c.cruce_id
    left join {{ ref('int_flow_factura_versiones') }} v on v.documento_version_id = c.documento_factura_id
    -- A newer run without a ready report must not displace a reportable result.
    where r.status = 'done' and r.report_ready and m.superseded_by_run_id is null
),
vigentes as (
    select *,
        dense_rank() over (
            partition by clave_negocio
            order by finished_at desc nulls last, conciliado_en desc, corrida_id desc
        ) as orden
    from cruces
),
estados as (
    select c.*,
        case
            when c.evaluated_revision is not null and v.extraction_revision is distinct from c.evaluated_revision
                then 'awaiting_processing'
            when c.evaluated_revision is null and v.extraido_en > c.conciliado_en then 'awaiting_processing'
            when fi.motivo_calidad = 'invalid_extraction' or pa.motivo_calidad = 'invalid_extraction'
                then 'invalid_extraction'
            when not c.validated_outcome and (fi.motivo_calidad is not null or pa.motivo_calidad is not null)
                then 'missing_required_fields'
            when c.resultado_codigo = 'matched' then 'matched'
            when c.resultado_codigo = 'bank_charge' then 'bank_charge_recognized'
            when c.resultado_codigo = 'no_charge' then 'no_amount_due'
            when c.resultado_codigo in ('pending', 'validated') then 'awaiting_payment'
            when c.resultado_codigo = 'unusable' then 'missing_required_fields'
            when c.resultado_codigo = 'review' and c.motivos like '%missing required fields%' then 'missing_required_fields'
            when c.resultado_codigo = 'review' then 'match_needs_review'
            else c.resultado_codigo
        end as motivo_estado_negocio
    from vigentes c
    left join {{ ref('int_flow_factura_versiones') }} v
        on v.documento_original_id = c.documento_factura_original_id and v.es_version_vigente
    left join {{ ref('int_flow_calidad_extraccion') }} fi
        on fi.document_id = coalesce(v.documento_version_id, c.documento_factura_id)
    left join {{ ref('int_flow_calidad_extraccion') }} pa on pa.document_id = c.documento_pago_id
    where c.orden = 1
)
select
    c.conciliado_en,
    case c.resultado_codigo
        when 'matched' then {{ rpt_text('Matched with the bank', 'Conciliada con el banco') }}
        when 'review' then {{ rpt_text('Review', 'Revisar') }}
        when 'pending' then {{ rpt_text('Pending payment', 'Pendiente de pago') }}
        when 'unidentified' then {{ rpt_text('Unidentified payment', 'Pago sin identificar') }}
        when 'bank_charge' then {{ rpt_text('Bank charge', 'Gasto bancario') }}
        when 'no_charge' then {{ rpt_text('No amount due', 'Sin importe a pagar') }}
        when 'validated' then {{ rpt_text('Extracted invoice confirmed in the ERP', 'Factura extraída confirmada en el ERP') }}
        when 'not_in_registry' then {{ rpt_text('Extracted invoice NOT registered in the ERP', 'Factura extraída NO registrada en el ERP') }}
        when 'unusable' then {{ rpt_text('Missing extraction data', 'Faltan datos de extracción') }}
    end as resultado,
    c.resultado_codigo,
    c.puntaje,
    coalesce(c.factura_original, c.factura) as factura,
    c.total_factura,
    c.monto_pago,
    c.referencia_pago,
    c.motivos,
    df.archivo as factura_extraida,
    dp.archivo as pago_extraido,
    ff.etiqueta as fuente_factura,
    fp.etiqueta as fuente_pago,
    c.reporte_excel,
    c.cruce_id,
    c.documento_factura_original_id as documento_factura_id,
    c.documento_pago_id,
    c.corrida_id,
    {{ estado_negocio('c.motivo_estado_negocio') }} as estado_negocio,
    c.motivo_estado_negocio
from estados c
left join {{ ref('stg_flow__documentos') }} df on df.documento_id = c.documento_factura_original_id
left join {{ ref('stg_flow__documentos') }} dp on dp.documento_id = c.documento_pago_id
left join {{ ref('stg_flow__fuentes') }} ff on ff.fuente_id = c.fuente_factura_id
left join {{ ref('stg_flow__fuentes') }} fp on fp.fuente_id = c.fuente_pago_id
