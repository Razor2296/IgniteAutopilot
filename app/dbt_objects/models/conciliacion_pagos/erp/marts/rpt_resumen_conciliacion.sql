{{ config(
    materialized='view',
    alias='rpt_resumen_conciliacion'
) }}

-- Totals per result: how many invoices/movements and for how much.
select
    resultado_codigo,
    resultado,
    count(*) as cantidad,
    sum(coalesce(total, 0)) as total_facturas,
    sum(coalesce(monto_banco, 0)) as total_banco,
    sum(saldo_pendiente) as saldo_pendiente
from {{ ref('rpt_conciliacion') }}
group by resultado_codigo, resultado
