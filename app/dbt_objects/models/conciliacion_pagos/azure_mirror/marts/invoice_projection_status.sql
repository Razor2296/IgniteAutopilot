{{ config(materialized='view', alias='invoice_projection_status') }}

SELECT extraction_id, template_used,
       COALESCE(JSON_VALUE(payload, '$.item_projection'), N'legacy') AS projection_status,
       TRY_CONVERT(bigint, JSON_VALUE(payload, '$.item_count')) AS expected_items
FROM {{ source('mirror', 'invoice_extractions') }}
