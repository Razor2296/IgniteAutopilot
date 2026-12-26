{{ config(
    materialized='ephemeral',
    alias='stg_erp__pagos'
) }}

-- Invoice payments. Primary key pago_id; natural key (factura_id, fecha_pago, monto, clave_pago),
-- clave_pago = payment reference or, without one, the method.
select
    pago_id,
    factura_id,
    movimiento_id,
    fecha_pago,
    monto,
    metodo,
    referencia,
    estado,
    clave_pago
from {{ source('erp', 'pagos') }}
