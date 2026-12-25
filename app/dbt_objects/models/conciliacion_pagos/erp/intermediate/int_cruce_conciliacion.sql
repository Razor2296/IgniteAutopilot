{{ config(
    materialized='view',
    alias='int_cruce_conciliacion'
) }}

{#
  Each invoice with the outgoing bank movement that pays it (one to one), with the criterion that confirmed it:
    3 payment already linked in ap.pagos · 2 same amount + invoice number in the bank · 1 same amount + supplier name.
  Always within the window around the invoice date (vars ventana_dias_antes / ventana_dias_despues).
  fecha_futura = 1 when the bank movement is dated after today: the report shows it for review and
  ap.usp_conciliar does not apply it unless asked to.
  ap.usp_conciliar reads this model to apply the reconciliation.
#}
with egresos as (
    select movimiento_id, fecha, monto, descripcion, referencia
    from {{ ref('stg_erp__movimientos') }}
    where tipo = 'egreso'
),

candidatos as (
    select p.factura_id, p.movimiento_id, 3 as puntaje
    from {{ ref('stg_erp__pagos') }} p
    join egresos e on e.movimiento_id = p.movimiento_id
    join {{ ref('stg_erp__facturas') }} f on f.factura_id = p.factura_id

    union all

    select f.factura_id, e.movimiento_id,
           case when e.descripcion like '%' + f.numero + '%' or e.referencia = f.numero then 2 else 1 end as puntaje
    from {{ ref('stg_erp__facturas') }} f
    join {{ ref('stg_erp__proveedores') }} pr on pr.proveedor_id = f.proveedor_id
    join egresos e
      on e.monto = f.total
     and e.fecha between dateadd(day, -{{ var('ventana_dias_antes') }}, f.fecha_emision)
                     and dateadd(day, {{ var('ventana_dias_despues') }}, f.fecha_emision)
     and (e.descripcion like '%' + f.numero + '%'
          or e.referencia = f.numero
          or (len(pr.palabra_clave) >= 4 and e.descripcion like '%' + pr.palabra_clave + '%'))
),

rankeados as (
    select factura_id, movimiento_id, puntaje,
           row_number() over (partition by factura_id order by puntaje desc, movimiento_id) as rn_factura,
           row_number() over (partition by movimiento_id order by puntaje desc, factura_id) as rn_movimiento
    from candidatos
)

select r.factura_id, r.movimiento_id, r.puntaje, c.{{ rpt_column('criterion', 'criterio') }} as criterio,
       case when e.fecha > cast(getdate() as date) then 1 else 0 end as fecha_futura
from rankeados r
join egresos e on e.movimiento_id = r.movimiento_id
join {{ ref('criterios_cruce') }} c on c.puntaje = r.puntaje
where r.rn_factura = 1 and r.rn_movimiento = 1
