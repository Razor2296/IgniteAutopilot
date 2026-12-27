{{ config(tags=['invoice_integrity']) }}

-- Source provenance is authoritative even if a fixture number is reused in the ERP.
select c.cruce_id, c.corrida_id
from {{ ref('stg_flow__cruces') }} c
where exists (
    select 1 from {{ source('ignite_flow', 'reconciliation_sources') }} s
    where s.id in (c.fuente_factura_id, c.fuente_pago_id)
      and s.location in (
          {% for seed in [ref('e2e_facturas'), ref('e2e_pagos')] %}
          'neon:{{ seed.schema | replace("'", "''") }}.{{ seed.identifier | replace("'", "''") }}'{{ "," if not loop.last }}
          {% endfor %}
      )
)
