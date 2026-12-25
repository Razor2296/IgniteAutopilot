{{ config(
    materialized='view',
    alias='rpt_flow_resumen_historico'
) }}

-- Frozen execution totals, including outcomes subsequently superseded.
select id as corrida_id, finished_at as finalizado_en, matched as conciliados,
       review as revisar, pending as pendientes, unidentified as sin_identificar
from {{ source('ignite_flow', 'reconciliation_runs') }}
where status = 'done' and report_ready and not es_prueba
