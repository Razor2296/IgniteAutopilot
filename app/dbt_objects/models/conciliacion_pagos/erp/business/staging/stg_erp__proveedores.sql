{{ config(
    materialized='view',
    alias='stg_erp__proveedores'
) }}

-- Proveedores con la palabra clave de su razón social (la que se busca en la descripción bancaria).
select
    proveedor_id,
    ruc,
    razon_social,
    left(razon_social, charindex(' ', razon_social + ' ') - 1) as palabra_clave,
    email,
    banco,
    cuenta_bancaria,
    activo
from {{ source('erp', 'proveedores') }}
