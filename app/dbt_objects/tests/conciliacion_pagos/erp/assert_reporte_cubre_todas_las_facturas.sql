-- The report has exactly one row per non-cancelled invoice and one per outgoing movement not used by the cross.
with esperado as (
    select (select count(*) from {{ ref('stg_erp__facturas') }})
         + (select count(*) from {{ ref('stg_erp__movimientos') }} m
            where m.tipo = 'egreso'
              and not exists (select 1 from {{ ref('int_cruce_conciliacion') }} c where c.movimiento_id = m.movimiento_id)) as filas
),
real as (
    select count(*) as filas from {{ ref('rpt_conciliacion') }}
)
select esperado.filas as esperado, real.filas as real
from esperado cross join real
where esperado.filas <> real.filas
