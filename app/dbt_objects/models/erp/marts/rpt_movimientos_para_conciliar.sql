-- What Ignite Autopilot reads as the 'payments' source (sqlserver:IgniteConciliacion.rpt.rpt_movimientos_para_conciliar):
-- outgoing bank movements.
select
    fecha,
    monto,
    descripcion,
    referencia,
    banco,
    numero_cuenta as cuenta
from {{ ref('stg_erp__movimientos') }}
where tipo = 'egreso'
