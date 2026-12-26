-- One-time upgrade of a verified operational snapshot. Run inside the caller's
-- transaction with bound parameters from the matching version of Neon mirror_outcomes.
-- The caller must compare the ordered outcomes and retain the original JSON for rollback.
SET NOCOUNT ON;
SET XACT_ABORT ON;
IF @@TRANCOUNT = 0 THROW 50100, 'An explicit upgrade transaction is required.', 1;
DECLARE @id uniqueidentifier = ?, @version bigint = ?, @original nvarchar(max) = ?, @verified nvarchar(max) = ?;
IF NOT EXISTS (
    SELECT 1 FROM mirror.reconciliation_runs WITH (UPDLOCK, HOLDLOCK)
    WHERE run_id = @id AND is_test = 0 AND mirror_version = @version
      AND outcomes COLLATE Latin1_General_100_BIN2 = @original COLLATE Latin1_General_100_BIN2
) THROW 50101, 'The operational snapshot has changed.', 1;

DECLARE @result nvarchar(max) = @original, @pos int = 0, @count int = (SELECT COUNT(*) FROM OPENJSON(@original));
IF @count <> (SELECT COUNT(*) FROM OPENJSON(@verified))
    THROW 50102, 'Inconsistent outcome count.', 1;
WHILE @pos < @count
BEGIN
    DECLARE @path nvarchar(64) = CONCAT('$[', @pos, ']');
    DECLARE @old nvarchar(max) = JSON_QUERY(@original, @path), @new nvarchar(max) = JSON_QUERY(@verified, @path);
    DECLARE @ref uniqueidentifier = JSON_VALUE(@new, '$.extraction_id');
    IF @old IS NULL OR @new IS NULL OR EXISTS (
        SELECT invoice_number COLLATE Latin1_General_100_BIN2, outcome, score, invoice_total, payment_amount, superseded_by_run_id
        FROM OPENJSON(@old) WITH (invoice_number nvarchar(4000), outcome nvarchar(100), score int,
            invoice_total decimal(38,10), payment_amount decimal(38,10), superseded_by_run_id uniqueidentifier)
        EXCEPT
        SELECT invoice_number COLLATE Latin1_General_100_BIN2, outcome, score, invoice_total, payment_amount, superseded_by_run_id
        FROM OPENJSON(@new) WITH (invoice_number nvarchar(4000), outcome nvarchar(100), score int,
            invoice_total decimal(38,10), payment_amount decimal(38,10), superseded_by_run_id uniqueidentifier)
    ) THROW 50103, 'Outcome evidence or ordering changed.', 1;
    IF JSON_VALUE(@old, '$.extraction_id') IS NOT NULL AND
       (@ref IS NULL OR CONVERT(uniqueidentifier, JSON_VALUE(@old, '$.extraction_id')) <> @ref)
        THROW 50104, 'Existing extraction link conflicts with Neon.', 1;
    IF @ref IS NOT NULL AND JSON_VALUE(@old, '$.extraction_id') IS NULL AND JSON_VALUE(@old, '$.superseded_by_run_id') IS NULL
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM mirror.invoice_extractions WHERE extraction_id = @ref)
            THROW 50105, 'Missing invoice header.', 1;
        SET @path = CONCAT(@path, '.extraction_id');
        SET @result = JSON_MODIFY(@result, @path, JSON_VALUE(@new, '$.extraction_id'));
    END;
    SET @pos += 1;
END;
IF @result COLLATE Latin1_General_100_BIN2 <> @original COLLATE Latin1_General_100_BIN2
    UPDATE mirror.reconciliation_runs SET outcomes = @result WHERE run_id = @id AND is_test = 0 AND mirror_version = @version;
