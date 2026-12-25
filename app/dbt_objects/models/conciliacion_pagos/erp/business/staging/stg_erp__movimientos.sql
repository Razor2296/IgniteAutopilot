{{ config(
    materialized='view',
    alias='stg_erp__movimientos'
) }}

-- Bank movements with their bank and account. Primary key movimiento_id; natural key
-- (cuenta_id, fecha, tipo, monto, clave_movimiento), clave_movimiento = reference or, without one, the description.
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
    m.conciliado,
    m.clave_movimiento,
    c.moneda
from {{ source('erp', 'movimientos_bancarios') }} m
join {{ ref('stg_erp__cuentas_bancarias') }} c on c.cuenta_id = m.cuenta_id
