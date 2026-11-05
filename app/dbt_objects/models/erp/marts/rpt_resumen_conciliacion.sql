-- Totales por resultado: cuántas facturas/movimientos y por cuánto.
select
    resultado,
    count(*) as cantidad,
    sum(coalesce(total, 0)) as total_facturas,
    sum(coalesce(monto_banco, 0)) as total_banco,
    sum(saldo_pendiente) as saldo_pendiente
from {{ ref('rpt_conciliacion') }}
group by resultado
