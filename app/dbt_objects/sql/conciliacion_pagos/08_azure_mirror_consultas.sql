/* Ignite · 08 · Latest conciliation invoices and their line items in Azure SQL.
   Apply 04_neon_mirror.sql first so the mirror views exist. Select a block and press F5 in SSMS. */

-- 1. Latest invoice headers, with an explicit current operational link
SELECT invoice_number, invoice_date, issuer, invoice_total, currency, item_count,
       outcome, payment_amount, file_name, processed_at, extraction_id
FROM mirror.latest_invoices
ORDER BY processed_at DESC, invoice_number;

-- 2. Latest invoices with each of their own line items
SELECT invoice_number, issuer, invoice_total, currency, outcome,
       item_number, Codigo_Item, Descripcion, Cantidad, Precio_Unitario, Importe_Total
FROM mirror.latest_invoice_items
ORDER BY processed_at DESC, invoice_number, item_number;

-- 3. One operational invoice and its items (change the number)
DECLARE @invoice nvarchar(200) = N'OAI-2026-8844';
SELECT invoice_number, issuer, invoice_total, currency, outcome, item_count
FROM mirror.latest_invoices
WHERE REPLACE(invoice_number, N' ', N'') = REPLACE(@invoice, N' ', N'');

SELECT item_number, Descripcion, Cantidad, Precio_Unitario, Importe_Total, Moneda
FROM mirror.latest_invoice_items
WHERE REPLACE(invoice_number, N' ', N'') = REPLACE(@invoice, N' ', N'')
ORDER BY item_number;

-- 4. Audit approved tests and live runs without changing operational views.
SELECT TOP (100) r.run_id, r.finished_at, r.is_test, r.mirror_version,
       o.outcome, o.score, o.invoice_number, o.foundry_status, o.agent,
       o.recommendation, o.confidence
FROM mirror.reconciliation_runs AS r
OUTER APPLY OPENJSON(r.outcomes) WITH (
    outcome nvarchar(100), score int, invoice_number nvarchar(200),
    foundry_status nvarchar(50) '$.foundry.status', agent nvarchar(200) '$.foundry.agent',
    recommendation nvarchar(100) '$.foundry.recommendation', confidence decimal(8, 6) '$.foundry.confidence'
) AS o
ORDER BY r.finished_at DESC, r.run_id;

-- 5. Raw invoices without a current line projection or awaiting a refreshed snapshot.
SELECT extraction_id, template_used, projection_status, expected_items
FROM mirror.invoice_projection_status
WHERE projection_status <> N'projected_items'
ORDER BY projection_status, extraction_id;

-- 6. Active outcome counts exclude practice and superseded rows.
SELECT outcome, COUNT_BIG(*) AS active_outcomes
FROM mirror.reconciliation_outcomes
GROUP BY outcome;

-- 7. Audit any extraction, including test data, by its exact ID. Set the ID before running.
DECLARE @extraction uniqueidentifier = NULL;
SELECT e.extraction_id, e.file_name, i.item_number, i.Numero_Factura, i.Descripcion, i.Importe_Total
FROM mirror.invoice_extractions AS e
LEFT JOIN mirror.invoice_extraction_items AS i ON i.extraction_id = e.extraction_id
WHERE e.extraction_id = @extraction
ORDER BY i.item_number;

-- 8. Review conflicting header values without modifying visibility or line items.
SELECT i.extraction_id, COUNT_BIG(*) AS partidas,
       COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Numero_Factura))), '')) AS numeros,
       COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Emisor))), '')) AS emisores,
       COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Moneda))), '')) AS monedas,
       COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Total_Factura))), '')) AS totales,
       MAX(CASE WHEN v.extraction_id IS NULL THEN 0 ELSE 1 END) AS visible_en_operacion
FROM mirror.invoice_extraction_items AS i
LEFT JOIN mirror.latest_invoices AS v ON v.extraction_id = i.extraction_id
GROUP BY i.extraction_id
HAVING COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Numero_Factura))), '')) > 1
    OR COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Emisor))), '')) > 1
    OR COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Moneda))), '')) > 1
    OR COUNT(DISTINCT NULLIF(UPPER(LTRIM(RTRIM(i.Total_Factura))), '')) > 1;
