{{ config(
    materialized='view',
    alias='stg_flow__cruces'
) }}

-- Operational reconciliation outcomes, flagged when they belong to the latest operational run.
select
    m.id as cruce_id,
    m.run_id as corrida_id,
    r.started_at as conciliado_en,
    r.report_path as reporte_excel,
    r.started_at = max(r.started_at) over () as es_ultima_corrida,
    m.outcome as resultado,
    m.score as puntaje,
    m.invoice_number as factura,
    m.invoice_total as total_factura,
    m.payment_amount as monto_pago,
    m.payment_reference as referencia_pago,
    m.reasons as motivos,
    m.invoice_document_id as documento_factura_id,
    m.payment_document_id as documento_pago_id,
    m.invoice_source_id as fuente_factura_id,
    m.payment_source_id as fuente_pago_id
from {{ source('ignite_flow', 'reconciliation_matches') }} m
join {{ source('ignite_flow', 'reconciliation_runs') }} r on r.id = m.run_id
where not r.es_prueba
  and coalesce(m.details ->> 'legacy_scope', '') <> 'synthetic_e2e'
