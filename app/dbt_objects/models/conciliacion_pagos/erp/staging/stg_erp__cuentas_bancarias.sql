select
    cuenta_id,
    banco,
    numero_cuenta,
    moneda,
    titular
from {{ source('erp', 'cuentas_bancarias') }}
