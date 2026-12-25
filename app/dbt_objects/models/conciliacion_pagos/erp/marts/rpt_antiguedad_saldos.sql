{{ config(
    materialized='view',
    alias='rpt_antiguedad_saldos'
) }}

-- Deuda pendiente por proveedor en tramos de antigüedad desde la emisión.
with pendientes as (
    select ruc, proveedor, moneda, total, datediff(day, fecha_emision, cast(getdate() as date)) as dias
    from {{ ref('rpt_conciliacion') }}
    where resultado_codigo in ('PENDING', 'OVERDUE')
)

select
    ruc, proveedor, moneda,
    sum(case when dias <= 30 then total else 0 end) as de_0_a_30,
    sum(case when dias between 31 and 60 then total else 0 end) as de_31_a_60,
    sum(case when dias between 61 and 90 then total else 0 end) as de_61_a_90,
    sum(case when dias > 90 then total else 0 end) as mas_de_90,
    sum(total) as total_pendiente,
    count(*) as facturas
from pendientes
group by ruc, proveedor, moneda
