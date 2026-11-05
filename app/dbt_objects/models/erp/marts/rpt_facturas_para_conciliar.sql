-- What Ignite Autopilot reads as the 'invoices' source (sqlserver:IgniteConciliacion.rpt.rpt_facturas_para_conciliar):
-- extracted invoices are validated against these rows.
select
    f.numero as numero_factura,
    p.ruc,
    p.razon_social as proveedor,
    f.fecha_emision,
    f.total,
    f.moneda,
    f.estado
from {{ ref('stg_erp__facturas') }} f
join {{ ref('stg_erp__proveedores') }} p on p.proveedor_id = f.proveedor_id
