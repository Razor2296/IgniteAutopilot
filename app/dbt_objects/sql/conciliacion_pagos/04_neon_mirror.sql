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
SELECT r.run_id, r.finished_at, o.outcome, o.score, o.invoice_number, o.invoice_total, o.payment_amount
FROM mirror.reconciliation_runs AS r
CROSS APPLY OPENJSON(r.outcomes) WITH (
    outcome nvarchar(100),
    score int,
    invoice_number nvarchar(200),
    invoice_total decimal(18, 2),
    payment_amount decimal(18, 2),
    superseded_by_run_id uniqueidentifier
) AS o
WHERE r.is_test = 0 AND o.superseded_by_run_id IS NULL;
GO
