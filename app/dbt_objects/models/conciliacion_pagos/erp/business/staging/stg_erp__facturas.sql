{{ config(
    materialized='view',
    alias='stg_erp__facturas'
) }}

-- Facturas con número normalizado; las anuladas no participan en la conciliación.
select
    factura_id,
    proveedor_id,
    upper(ltrim(rtrim(numero))) as numero,
    fecha_emision,
    fecha_vencimiento,
    moneda,
    subtotal,
    igv,
    total,
    estado
from {{ source('erp', 'facturas') }}
where estado <> 'anulada'
