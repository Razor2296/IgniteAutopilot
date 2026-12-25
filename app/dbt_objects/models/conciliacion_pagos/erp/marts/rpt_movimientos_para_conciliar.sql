{{ config(
    materialized='view',
    alias='rpt_movimientos_para_conciliar'
) }}

-- What Ignite Autopilot reads as the 'payments' source (sqlserver:IgniteConciliacion.rpt.rpt_movimientos_para_conciliar):
-- outgoing bank movements, with their direction stated so Autopilot never guesses it from the sign.
-- Primary key movimiento_id (last column: Autopilot finds date, amount and description by header name, first match wins).
select
    fecha,
    monto,
    descripcion,
    referencia,
    banco,
    numero_cuenta as cuenta,
    tipo,
    movimiento_id,
    moneda
from {{ ref('stg_erp__movimientos') }}
where tipo = 'egreso'
