-- Every synthetic invoice has exactly one outgoing payment with the same amount and invoice reference.
select f.numero_factura
from {{ ref('e2e_facturas') }} as f
full outer join {{ ref('e2e_pagos') }} as p
    on p.referencia = 'PAGO-' || f.numero_factura
where f.numero_factura is null
   or p.referencia is null
   or f.total::numeric <> p.monto::numeric
   or p.direccion <> 'egreso'
