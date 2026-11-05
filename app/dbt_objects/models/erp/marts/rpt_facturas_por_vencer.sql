-- Facturas sin pago con los días que faltan para vencer (negativos = vencidas).
select
    ruc, proveedor, factura, fecha_emision, fecha_vencimiento, moneda, total,
    datediff(day, cast(getdate() as date), fecha_vencimiento) as dias_para_vencer,
    case when fecha_vencimiento < cast(getdate() as date) then 'Vencida'
         when fecha_vencimiento <= dateadd(day, 7, cast(getdate() as date)) then 'Vence esta semana'
         else 'Al día' end as situacion
from {{ ref('rpt_conciliacion') }}
where resultado in ('PENDIENTE DE PAGO', 'VENCIDA SIN PAGO')
