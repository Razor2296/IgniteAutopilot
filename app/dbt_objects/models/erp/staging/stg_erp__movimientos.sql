-- Movimientos bancarios con su banco y cuenta.
select
    m.movimiento_id,
    m.cuenta_id,
    c.banco,
    c.numero_cuenta,
    m.fecha,
    m.descripcion,
    m.referencia,
    m.monto,
    m.tipo,
    m.conciliado
from {{ source('erp', 'movimientos_bancarios') }} m
join {{ ref('stg_erp__cuentas_bancarias') }} c on c.cuenta_id = m.cuenta_id
