{{ config(materialized='view', alias='reconciliation_outcomes') }}

WITH snapshots AS (
    SELECT run_id, finished_at, outcomes, is_test FROM {{ source('mirror', 'reconciliation_runs') }}
)
SELECT r.run_id, r.finished_at, o.outcome, o.score, o.invoice_number, o.invoice_total, o.payment_amount,
       o.extraction_id, o.foundry_status, o.foundry_agent, o.recommendation, o.confidence
FROM snapshots AS r
CROSS APPLY OPENJSON(r.outcomes) WITH (
    outcome nvarchar(100),
    score int,
    invoice_number nvarchar(200),
    invoice_total decimal(18, 2),
    payment_amount decimal(18, 2),
    extraction_id uniqueidentifier,
    is_test bit,
    foundry_status nvarchar(100) '$.foundry.status',
    foundry_agent nvarchar(200) '$.foundry.agent',
    recommendation nvarchar(200) '$.foundry.recommendation',
    confidence decimal(10, 4) '$.foundry.confidence',
    superseded_by_run_id uniqueidentifier
) AS o
WHERE r.is_test = 0 AND ISNULL(o.is_test, 0) = 0 AND o.superseded_by_run_id IS NULL
