{{ config(
    materialized='view',
    alias='rpt_facturas_por_vencer'
) }}

-- Unpaid invoices with the days left until they fall due (negative = overdue).
select
    ruc, proveedor, factura, fecha_emision, fecha_vencimiento, moneda, total,
    datediff(day, cast(getdate() as date), fecha_vencimiento) as dias_para_vencer,
    case when fecha_vencimiento < cast(getdate() as date) then {{ rpt_text('Overdue', 'Vencida') }}
         when fecha_vencimiento <= dateadd(day, 7, cast(getdate() as date)) then {{ rpt_text('Due this week', 'Vence esta semana') }}
         else {{ rpt_text('On time', 'Al día') }} end as situacion,
    factura_id
from {{ ref('rpt_conciliacion') }}
where resultado_codigo in ('PENDING', 'OVERDUE')
