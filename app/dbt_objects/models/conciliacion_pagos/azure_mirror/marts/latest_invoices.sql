{{ config(materialized='view', alias='latest_invoices') }}

WITH item_headers AS (
    SELECT
        i.extraction_id,
        MAX(i.Numero_Factura) AS invoice_number,
        MAX(i.Fecha_Factura) AS invoice_date,
        MAX(i.Emisor) AS issuer,
        MAX(i.RFC_Emisor) AS issuer_tax_id,
        MAX(i.Receptor) AS recipient,
        MAX(i.Subtotal) AS subtotal,
        MAX(i.IVA) AS tax_amount,
        MAX(i.Total_Factura) AS invoice_total,
        MAX(i.Moneda) AS currency,
        COUNT(*) AS item_count
    FROM {{ source('mirror', 'invoice_extraction_items') }} AS i
    GROUP BY i.extraction_id
),
normalized AS (
    SELECT
        e.extraction_id,
        e.file_name,
        e.processed_at,
        e.template_used,
        h.invoice_number,
        h.invoice_date,
        h.issuer,
        h.issuer_tax_id,
        h.recipient,
        h.subtotal,
        h.tax_amount,
        h.invoice_total,
        h.currency,
        h.item_count,
        o.run_id AS reconciliation_run_id,
        o.finished_at AS reconciled_at,
        o.outcome, o.score, o.payment_amount, o.foundry_status, o.foundry_agent, o.recommendation, o.confidence,
        NULLIF(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(LTRIM(RTRIM(h.invoice_number))), N' ', N''), N'-', N''), N'.', N''), N'/', N''), N'_', N''), N'') AS invoice_key,
        NULLIF(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(LTRIM(RTRIM(h.issuer))), N' ', N''), N'-', N''), N'.', N''), N'/', N''), N'_', N''), N'') AS issuer_key
    FROM {{ source('mirror', 'invoice_extractions') }} AS e
    INNER JOIN item_headers AS h ON h.extraction_id = e.extraction_id
    -- Require an active production link before ranking. A number alone cannot identify an extraction.
    CROSS APPLY (
        SELECT TOP (1) c.*
        FROM {{ ref('reconciliation_outcomes') }} AS c
        WHERE c.extraction_id = e.extraction_id
        ORDER BY c.finished_at DESC, c.run_id DESC
    ) AS o
    WHERE COALESCE(JSON_VALUE(e.payload, '$.item_projection'), N'legacy') IN (N'projected_items', N'legacy')
),
ranked AS (
    SELECT
        n.*,
        ROW_NUMBER() OVER (
            PARTITION BY
                CASE
                    WHEN n.invoice_key IS NULL OR n.invoice_key = N'NOENCONTRADO'
                      OR n.issuer_key IS NULL OR n.issuer_key = N'NOENCONTRADO'
                    THEN CONVERT(nvarchar(36), n.extraction_id)
                    ELSE n.invoice_key + N'|' + n.issuer_key
                END
            ORDER BY n.processed_at DESC, n.extraction_id DESC
        ) AS version_rank
    FROM normalized AS n
)
SELECT
    r.extraction_id,
    r.file_name,
    r.processed_at,
    r.template_used,
    r.invoice_number,
    r.invoice_date,
    r.issuer,
    r.issuer_tax_id,
    r.recipient,
    r.subtotal,
    r.tax_amount,
    r.invoice_total,
    r.currency,
    r.item_count,
    r.reconciliation_run_id,
    r.reconciled_at,
    r.outcome,
    r.score,
    r.payment_amount,
    r.foundry_status,
    r.foundry_agent,
    r.recommendation,
    r.confidence
FROM ranked AS r
WHERE r.version_rank = 1
