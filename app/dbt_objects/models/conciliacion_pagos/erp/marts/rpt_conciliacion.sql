{{ config(
    materialized='view',
    alias='rpt_conciliacion'
) }}

-- The reconciliation report: each invoice (matched, to review, overdue or pending) and each outgoing movement without an
-- invoice (unidentified payment or bank charge). resultado_codigo is stable (filters use it); resultado and criterio are
-- English unless the project runs with report_language: es. Keys: factura_id (one row per invoice) and movimiento_id
-- (each outgoing movement appears once: on the invoice it pays or as its own row).
with facturas as (
    select
        case when c.movimiento_id is not null and c.fecha_futura = 0 then 'MATCHED'
             when c.movimiento_id is not null then 'REVIEW_FUTURE_DATE'
             when f.fecha_vencimiento < cast(getdate() as date) then 'OVERDUE'
             else 'PENDING' end as resultado_codigo,
        c.criterio,
        p.ruc, p.razon_social as proveedor, f.numero as factura, f.fecha_emision, f.fecha_vencimiento,
        f.moneda, f.subtotal, f.igv, f.total, f.estado as estado_erp,
        m.fecha as fecha_pago_banco, m.monto as monto_banco, m.referencia as referencia_banco,
        m.descripcion as detalle_banco, m.banco, m.numero_cuenta,
        datediff(day, f.fecha_emision, m.fecha) as dias_hasta_pago,
        case when c.movimiento_id is null and f.fecha_vencimiento < cast(getdate() as date)
             then datediff(day, f.fecha_vencimiento, cast(getdate() as date)) end as dias_vencida,
        case when c.movimiento_id is null or c.fecha_futura = 1 then f.total else 0 end as saldo_pendiente,
        cast(null as nvarchar(100)) as palabra_gasto,
        f.factura_id,
        c.movimiento_id
    from {{ ref('stg_erp__facturas') }} f
    join {{ ref('stg_erp__proveedores') }} p on p.proveedor_id = f.proveedor_id
    left join {{ ref('int_cruce_conciliacion') }} c on c.factura_id = f.factura_id
    left join {{ ref('stg_erp__movimientos') }} m on m.movimiento_id = c.movimiento_id
),

egresos_sin_factura as (
    -- palabra_gasto: the (longest) bank-charge word found in the description; it makes the movement a bank charge.
    select m.*,
           (select top 1 g.palabra from {{ ref('palabras_gasto_bancario') }} g
            where upper(m.descripcion) like '%' + g.palabra + '%'
            order by len(g.palabra) desc, g.palabra) as palabra_gasto
    from {{ ref('stg_erp__movimientos') }} m
    where m.tipo = 'egreso'
      and not exists (select 1 from {{ ref('int_cruce_conciliacion') }} c where c.movimiento_id = m.movimiento_id)
),

sin_factura as (
    select
        case when m.palabra_gasto is not null then 'BANK_CHARGE' else 'UNIDENTIFIED' end as resultado_codigo,
        cast(null as nvarchar(200)) as criterio,
        cast(null as char(11)) as ruc, cast(null as nvarchar(200)) as proveedor, cast(null as nvarchar(20)) as factura,
        cast(null as date) as fecha_emision, cast(null as date) as fecha_vencimiento, cast(null as char(3)) as moneda,
        cast(null as decimal(18, 2)) as subtotal, cast(null as decimal(18, 2)) as igv, cast(null as decimal(18, 2)) as total,
        cast(null as nvarchar(20)) as estado_erp,
        m.fecha, m.monto, m.referencia, m.descripcion, m.banco, m.numero_cuenta,
        cast(null as int) as dias_hasta_pago, cast(null as int) as dias_vencida, cast(0 as decimal(18, 2)) as saldo_pendiente,
        m.palabra_gasto,
        cast(null as int) as factura_id,
        m.movimiento_id
    from egresos_sin_factura m
),

filas as (
    select * from facturas
    union all
    select * from sin_factura
),
estados as (
    select *, case resultado_codigo
        when 'MATCHED' then 'matched'
        when 'BANK_CHARGE' then 'bank_charge_recognized'
        when 'REVIEW_FUTURE_DATE' then 'match_needs_review'
        when 'UNIDENTIFIED' then 'unidentified'
        else 'awaiting_payment'
    end as motivo_estado_negocio
    from filas
)

select
    case resultado_codigo when 'MATCHED' then 1 when 'REVIEW_FUTURE_DATE' then 2 when 'OVERDUE' then 3
                          when 'PENDING' then 4 when 'UNIDENTIFIED' then 5 else 6 end as orden,
    resultado_codigo,
    case resultado_codigo
        when 'MATCHED' then {{ rpt_text('MATCHED', 'CONCILIADA') }}
        when 'REVIEW_FUTURE_DATE' then {{ rpt_text('REVIEW: FUTURE PAYMENT DATE', 'POR REVISAR: FECHA DE PAGO FUTURA') }}
        when 'OVERDUE' then {{ rpt_text('OVERDUE, UNPAID', 'VENCIDA SIN PAGO') }}
        when 'PENDING' then {{ rpt_text('PENDING PAYMENT', 'PENDIENTE DE PAGO') }}
        when 'UNIDENTIFIED' then {{ rpt_text('UNIDENTIFIED PAYMENT', 'PAGO SIN IDENTIFICAR') }}
        else {{ rpt_text('BANK CHARGE', 'GASTO BANCARIO') }}
    end as resultado,
    case resultado_codigo
        when 'REVIEW_FUTURE_DATE' then criterio + ' · ' + {{ rpt_text('payment dated after today', 'pago con fecha posterior a hoy') }}
        when 'UNIDENTIFIED' then {{ rpt_text('No invoice matches', 'Ninguna factura coincide') }}
        when 'BANK_CHARGE' then {{ rpt_text('Bank commission or charge', 'Comisión o cargo del banco') }}
        else criterio
    end as criterio,
    ruc, proveedor, factura, fecha_emision, fecha_vencimiento, moneda, subtotal, igv, total, estado_erp,
    fecha_pago_banco, monto_banco, referencia_banco, detalle_banco, banco, numero_cuenta,
    dias_hasta_pago, dias_vencida, saldo_pendiente,
    palabra_gasto,
    factura_id,
    movimiento_id,
    {{ estado_negocio('motivo_estado_negocio') }} as estado_negocio,
    motivo_estado_negocio
from estados
