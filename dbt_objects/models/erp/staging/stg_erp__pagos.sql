select
    pago_id,
    factura_id,
    movimiento_id,
    fecha_pago,
    monto,
    metodo,
    referencia,
    estado
from {{ source('erp', 'pagos') }}
