{{ config(materialized='view', alias='latest_invoice_items') }}

SELECT
    inv.extraction_id,
    inv.invoice_number,
    inv.invoice_date,
    inv.issuer,
    inv.invoice_total,
    inv.currency,
    inv.outcome,
    inv.reconciliation_run_id,
    inv.file_name,
    inv.processed_at,
    i.item_number,
    i.Codigo_Item,
    i.Descripcion,
    i.Cantidad,
    i.Precio_Unitario,
    i.Importe_Total,
    i.Subtotal,
    i.IVA,
    i.Moneda,
    i.fields
FROM {{ ref('latest_invoices') }} AS inv
INNER JOIN {{ source('mirror', 'invoice_extraction_items') }} AS i
    ON i.extraction_id = inv.extraction_id
