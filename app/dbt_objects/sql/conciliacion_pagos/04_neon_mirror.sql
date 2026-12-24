IF SCHEMA_ID(N'mirror') IS NULL
    EXEC (N'CREATE SCHEMA mirror');
GO

IF OBJECT_ID(N'mirror.reconciliation_runs', N'U') IS NULL
    CREATE TABLE mirror.reconciliation_runs (
        run_id uniqueidentifier NOT NULL PRIMARY KEY,
        finished_at datetimeoffset NOT NULL,
        matched int NOT NULL,
        review int NOT NULL,
        pending int NOT NULL,
        unidentified int NOT NULL,
        outcomes nvarchar(max) NOT NULL CHECK (ISJSON(outcomes) = 1)
    );
GO

IF COL_LENGTH(N'mirror.reconciliation_runs', N'is_test') IS NULL
    ALTER TABLE mirror.reconciliation_runs
        ADD is_test bit NOT NULL CONSTRAINT DF_reconciliation_runs_is_test DEFAULT (0);
GO

IF COL_LENGTH(N'mirror.reconciliation_runs', N'mirror_version') IS NULL
    ALTER TABLE mirror.reconciliation_runs
        ADD mirror_version bigint NOT NULL CONSTRAINT DF_reconciliation_runs_mirror_version DEFAULT (0);
GO

CREATE OR ALTER VIEW mirror.reconciliation_outcomes AS
SELECT r.run_id, r.finished_at, o.outcome, o.score, o.invoice_number, o.invoice_total, o.payment_amount,
       o.extraction_id, o.foundry_status, o.foundry_agent, o.recommendation, o.confidence
FROM mirror.reconciliation_runs AS r
CROSS APPLY OPENJSON(r.outcomes) WITH (
    outcome nvarchar(100),
    score int,
    invoice_number nvarchar(200),
    invoice_total decimal(18, 2),
    payment_amount decimal(18, 2),
    extraction_id uniqueidentifier,
    foundry_status nvarchar(100) '$.foundry.status',
    foundry_agent nvarchar(200) '$.foundry.agent',
    recommendation nvarchar(200) '$.foundry.recommendation',
    confidence decimal(10, 4) '$.foundry.confidence',
    superseded_by_run_id uniqueidentifier
) AS o
WHERE r.is_test = 0 AND o.superseded_by_run_id IS NULL;
GO

CREATE OR ALTER VIEW mirror.invoice_projection_status AS
SELECT extraction_id, template_used,
       COALESCE(JSON_VALUE(payload, '$.item_projection'), N'legacy') AS projection_status,
       TRY_CONVERT(bigint, JSON_VALUE(payload, '$.item_count')) AS expected_items
FROM mirror.invoice_extractions;
GO

CREATE OR ALTER VIEW mirror.latest_invoices AS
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
    FROM mirror.invoice_extraction_items AS i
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
        NULLIF(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(LTRIM(RTRIM(h.invoice_number))), N' ', N''), N'-', N''), N'.', N''), N'/', N''), N'_', N''), N'') AS invoice_key,
        NULLIF(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(LTRIM(RTRIM(h.issuer))), N' ', N''), N'-', N''), N'.', N''), N'/', N''), N'_', N''), N'') AS issuer_key
    FROM mirror.invoice_extractions AS e
    INNER JOIN item_headers AS h ON h.extraction_id = e.extraction_id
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
),
latest AS (
    SELECT n.*, COUNT(*) OVER (PARTITION BY n.invoice_key) AS candidate_count
    FROM ranked AS n
    WHERE n.version_rank = 1
),
current_outcomes AS (
    SELECT o.*, NULLIF(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(LTRIM(RTRIM(o.invoice_number))), N' ', N''), N'-', N''), N'.', N''), N'/', N''), N'_', N''), N'') AS invoice_key
    FROM mirror.reconciliation_outcomes AS o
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
    o.run_id AS reconciliation_run_id,
    o.finished_at AS reconciled_at,
    o.outcome,
    o.score,
    o.payment_amount,
    o.foundry_status,
    o.foundry_agent,
    o.recommendation,
    o.confidence
FROM latest AS r
OUTER APPLY (
    SELECT TOP (1) c.*
    FROM current_outcomes AS c
    WHERE c.extraction_id = r.extraction_id
       OR (c.extraction_id IS NULL AND r.candidate_count = 1
           AND r.invoice_key <> N'NOENCONTRADO' AND c.invoice_key = r.invoice_key)
    ORDER BY CASE WHEN c.extraction_id IS NOT NULL THEN 0 ELSE 1 END,
             c.finished_at DESC, c.run_id DESC
) AS o;
GO

CREATE OR ALTER VIEW mirror.latest_invoice_items AS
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
FROM mirror.latest_invoices AS inv
INNER JOIN mirror.invoice_extraction_items AS i
    ON i.extraction_id = inv.extraction_id;
GO
