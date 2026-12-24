-- The fourth pair deliberately requires review. Check missing, extra and duplicate rows too.
with expected(numero, total, monto) as (
    values ('FAC-2026-001', 1180, 1180), ('FAC-2026-002', 2360, 2360),
           ('FAC-2026-003', 885, 885), ('FAC-2026-004', 500, 480)
), actual as (
    select f.numero_factura, f.total::numeric, p.monto::numeric
    from {{ ref('e2e_facturas') }} f
    full join {{ ref('e2e_pagos') }} p
      on p.referencia = 'PAGO-' || f.numero_factura and p.direccion = 'egreso'
     and f.moneda = 'PEN' and p.moneda = f.moneda
)
(select * from actual except all select * from expected)
union all
(select * from expected except all select * from actual)
