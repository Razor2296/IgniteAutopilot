{{ config(
    materialized='view',
    alias='int_flow_calidad_extraccion'
) }}

-- Check the fields needed to reconcile each supported extraction.
select
    x.document_id,
    case
        when x.doc_kind not in ('factura', 'comprobante_pago', 'estado_cuenta', 'pagos_excel')
            or coalesce(jsonb_array_length(x.rows), 0) = 0 then 'invalid_extraction'
        when x.doc_kind = 'factura'
            and not ({{ campo_extraccion_presente('x.doc_number') }}
                     or {{ campo_extraccion_presente('x.counterparty') }}
                     or x.doc_date is not null or x.amount is not null)
            then 'invalid_extraction'
        when x.doc_kind = 'factura'
            and (not {{ campo_extraccion_presente('x.doc_number') }}
                 or not {{ campo_extraccion_presente('x.counterparty') }}
                 or not {{ campo_extraccion_presente('x.currency') }}
                 or x.doc_date is null or x.amount is null
                 or (x.template = 'Invoice_Standard' and exists (
                     select 1 from jsonb_array_elements(x.rows) as item(datos)
                     where not {{ campo_extraccion_presente("datos ->> 'Descripcion'") }}
                        or not {{ campo_extraccion_presente("datos ->> 'Cantidad'") }}
                        or not {{ campo_extraccion_presente("datos ->> 'Precio_Unitario'") }}
                        or not ({{ campo_extraccion_presente("datos ->> 'Importe_Individual'") }}
                                or {{ campo_extraccion_presente("datos ->> 'Importe_Total'") }})
                 )))
            then 'missing_required_fields'
        when x.doc_kind = 'comprobante_pago' and (x.amount is null or x.doc_date is null)
            then 'missing_required_fields'
        when x.doc_kind = 'estado_cuenta' and exists (
            select 1 from jsonb_array_elements(x.rows) as item(datos)
            where not {{ campo_extraccion_presente("datos ->> 'Fecha_Movimiento'") }}
               or not ({{ campo_extraccion_presente("datos ->> 'Deposito'") }}
                       or {{ campo_extraccion_presente("datos ->> 'Retiro'") }})
        ) then 'missing_required_fields'
    end as motivo_calidad
from {{ source('ignite_flow', 'extractions') }} x
