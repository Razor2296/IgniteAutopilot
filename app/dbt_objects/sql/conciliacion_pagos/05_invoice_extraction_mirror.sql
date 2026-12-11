IF OBJECT_ID(N'mirror.invoice_extractions', N'U') IS NULL
    CREATE TABLE mirror.invoice_extractions (
        extraction_id uniqueidentifier NOT NULL PRIMARY KEY,
        payload nvarchar(max) NOT NULL CHECK (ISJSON(payload) = 1)
    );

IF COL_LENGTH(N'mirror.invoice_extractions', N'file_name') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD file_name AS (JSON_VALUE(payload, '$.file_name'));

IF COL_LENGTH(N'mirror.invoice_extractions', N'processed_at') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD processed_at AS (TRY_CONVERT(datetimeoffset(7), JSON_VALUE(payload, '$.processed_at')));

IF COL_LENGTH(N'mirror.invoice_extractions', N'template_used') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD template_used AS (JSON_VALUE(payload, '$.template_used'));

IF COL_LENGTH(N'mirror.invoice_extractions', N'file_type') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD file_type AS (JSON_VALUE(payload, '$.file_type'));

IF COL_LENGTH(N'mirror.invoice_extractions', N'file_size_bytes') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD file_size_bytes AS (TRY_CONVERT(bigint, JSON_VALUE(payload, '$.file_size_bytes')));

IF COL_LENGTH(N'mirror.invoice_extractions', N'llm_provider') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD llm_provider AS (JSON_VALUE(payload, '$.llm_provider'));

IF COL_LENGTH(N'mirror.invoice_extractions', N'model_used') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD model_used AS (JSON_VALUE(payload, '$.model_used'));

IF COL_LENGTH(N'mirror.invoice_extractions', N'duration_seconds') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD duration_seconds AS (TRY_CONVERT(decimal(18, 3), JSON_VALUE(payload, '$.duration_seconds')));

IF COL_LENGTH(N'mirror.invoice_extractions', N'prompt_tokens') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD prompt_tokens AS (TRY_CONVERT(int, JSON_VALUE(payload, '$.prompt_tokens')));

IF COL_LENGTH(N'mirror.invoice_extractions', N'completion_tokens') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD completion_tokens AS (TRY_CONVERT(int, JSON_VALUE(payload, '$.completion_tokens')));

IF COL_LENGTH(N'mirror.invoice_extractions', N'total_tokens') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD total_tokens AS (TRY_CONVERT(int, JSON_VALUE(payload, '$.total_tokens')));

IF COL_LENGTH(N'mirror.invoice_extractions', N'extracted_info') IS NULL
    ALTER TABLE mirror.invoice_extractions ADD extracted_info AS (JSON_QUERY(payload, '$.extracted_info'));


DECLARE @payloads nvarchar(max) = ?;

DECLARE @source TABLE (
    extraction_id uniqueidentifier NOT NULL PRIMARY KEY,
    payload nvarchar(max) NOT NULL
);

INSERT INTO @source (extraction_id, payload)
SELECT JSON_VALUE(j.value, '$.extraction_id'), j.value
FROM OPENJSON(@payloads) AS j;

MERGE mirror.invoice_extractions WITH (HOLDLOCK) AS target
USING @source AS source ON target.extraction_id = source.extraction_id
WHEN MATCHED AND target.payload COLLATE Latin1_General_100_BIN2
    <> source.payload COLLATE Latin1_General_100_BIN2 THEN
    UPDATE SET payload = source.payload
WHEN NOT MATCHED BY TARGET THEN
    INSERT (extraction_id, payload) VALUES (source.extraction_id, source.payload);

IF EXISTS (
    SELECT 1 FROM @source AS source
    LEFT JOIN mirror.invoice_extractions AS target ON target.extraction_id = source.extraction_id
    WHERE target.extraction_id IS NULL OR target.payload COLLATE Latin1_General_100_BIN2
        <> source.payload COLLATE Latin1_General_100_BIN2
)
    THROW 50001, 'Azure invoice extraction mirror verification failed.', 1;
