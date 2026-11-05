-- EL reporte de conciliación: cada factura (conciliada, vencida o pendiente) y cada egreso sin factura.
with facturas as (
    select
        case when c.movimiento_id is not null then 1
             when f.fecha_vencimiento < cast(getdate() as date) then 2 else 3 end as orden,
        case when c.movimiento_id is not null then 'CONCILIADA'
             when f.fecha_vencimiento < cast(getdate() as date) then 'VENCIDA SIN PAGO'
             else 'PENDIENTE DE PAGO' end as resultado,
        c.criterio,
        p.ruc, p.razon_social as proveedor, f.numero as factura, f.fecha_emision, f.fecha_vencimiento,
        f.moneda, f.subtotal, f.igv, f.total, f.estado as estado_erp,
        m.fecha as fecha_pago_banco, m.monto as monto_banco, m.referencia as referencia_banco,
        m.descripcion as detalle_banco, m.banco, m.numero_cuenta,
        datediff(day, f.fecha_emision, m.fecha) as dias_hasta_pago,
        case when c.movimiento_id is null and f.fecha_vencimiento < cast(getdate() as date)
             then datediff(day, f.fecha_vencimiento, cast(getdate() as date)) end as dias_vencida,
        case when c.movimiento_id is null then f.total else 0 end as saldo_pendiente
    from {{ ref('stg_erp__facturas') }} f
    join {{ ref('stg_erp__proveedores') }} p on p.proveedor_id = f.proveedor_id
    left join {{ ref('int_cruce_conciliacion') }} c on c.factura_id = f.factura_id
    left join {{ ref('stg_erp__movimientos') }} m on m.movimiento_id = c.movimiento_id
),

sin_identificar as (
    select
        4 as orden, 'PAGO SIN IDENTIFICAR' as resultado, 'Ninguna factura coincide' as criterio,
        cast(null as char(11)) as ruc, cast(null as nvarchar(200)) as proveedor, cast(null as nvarchar(20)) as factura,
        cast(null as date) as fecha_emision, cast(null as date) as fecha_vencimiento, cast(null as char(3)) as moneda,
        cast(null as decimal(18, 2)) as subtotal, cast(null as decimal(18, 2)) as igv, cast(null as decimal(18, 2)) as total,
        cast(null as nvarchar(20)) as estado_erp,
        m.fecha, m.monto, m.referencia, m.descripcion, m.banco, m.numero_cuenta,
        cast(null as int) as dias_hasta_pago, cast(null as int) as dias_vencida, cast(0 as decimal(18, 2)) as saldo_pendiente
    from {{ ref('stg_erp__movimientos') }} m
    where m.tipo = 'egreso'
      and not exists (select 1 from {{ ref('int_cruce_conciliacion') }} c where c.movimiento_id = m.movimiento_id)
)

select * from facturas
union all
select * from sin_identificar
