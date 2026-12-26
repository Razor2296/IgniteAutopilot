{% macro azure_mirror_payload() -%}
  cast(N'' as nvarchar(max))
  {%- for idx in range(env_var('DBT_AZURE_MIRROR_CHUNKS', '0') | int) %}
    + N'{{ env_var('DBT_AZURE_MIRROR_CHUNK_' ~ idx) | replace("'", "''") }}'
  {%- endfor %}
{%- endmacro %}

{% macro azure_invoice_extractions_sql() %}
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
{% endmacro %}

{% macro azure_invoice_items_sql() %}
IF OBJECT_ID(N'mirror.invoice_extraction_items', N'U') IS NULL
    CREATE TABLE mirror.invoice_extraction_items (
        extraction_id uniqueidentifier NOT NULL,
        item_number bigint NOT NULL,
        Codigo_Item nvarchar(max) NULL,
        Descripcion nvarchar(max) NULL,
        Cantidad nvarchar(max) NULL,
        Precio_Unitario nvarchar(max) NULL,
        Importe_Total nvarchar(max) NULL,
        Numero_Factura nvarchar(max) NULL,
        Fecha_Factura nvarchar(max) NULL,
        Emisor nvarchar(max) NULL,
        Receptor nvarchar(max) NULL,
        RFC_Emisor nvarchar(max) NULL,
        Subtotal nvarchar(max) NULL,
        IVA nvarchar(max) NULL,
        Total_Factura nvarchar(max) NULL,
        Moneda nvarchar(max) NULL,
        fields nvarchar(max) NOT NULL CHECK (ISJSON(fields) = 1),
        CONSTRAINT PK_invoice_extraction_items PRIMARY KEY (extraction_id, item_number),
        CONSTRAINT FK_invoice_extraction_items_extraction FOREIGN KEY (extraction_id)
            REFERENCES mirror.invoice_extractions (extraction_id)
    );



-- Preserve the existing reporting column while retaining the original template keys in fields.
SELECT item.extraction_id, item.item_number, item.fields, template.*,
       COALESCE(NULLIF(NULLIF(template.Importe_Individual, N''), N'NO_ENCONTRADO'), template.legacy_amount) AS Importe_Total
INTO #invoice_extraction_item_source
FROM OPENJSON(@payloads) WITH (
    extraction_id uniqueidentifier '$.extraction_id',
    item_number bigint '$.item_number',
    fields nvarchar(max) '$.fields' AS JSON
) AS item
CROSS APPLY OPENJSON(item.fields) WITH (
    Codigo_Item nvarchar(max) '$.Codigo_Item',
    Descripcion nvarchar(max) '$.Descripcion',
    Cantidad nvarchar(max) '$.Cantidad',
    Precio_Unitario nvarchar(max) '$.Precio_Unitario',
    Importe_Individual nvarchar(max) '$.Importe_Individual',
    legacy_amount nvarchar(max) '$.Importe_Total',
    Numero_Factura nvarchar(max) '$.Numero_Factura',
    Fecha_Factura nvarchar(max) '$.Fecha_Factura',
    Emisor nvarchar(max) '$.Emisor',
    Receptor nvarchar(max) '$.Receptor',
    RFC_Emisor nvarchar(max) '$.RFC_Emisor',
    Subtotal nvarchar(max) '$.Subtotal',
    IVA nvarchar(max) '$.IVA',
    Total_Factura nvarchar(max) '$.Total_Factura',
    Moneda nvarchar(max) '$.Moneda'
) AS template;

-- Only a complete per-extraction snapshot can retire an old line. A missing
-- array, an unknown parent or a truncated sequence aborts the entire transaction.
IF @payloads IS NULL OR LEFT(LTRIM(@payloads), 1) <> N'['
   OR (SELECT COUNT_BIG(*) FROM OPENJSON(@payloads)) <> (SELECT COUNT_BIG(*) FROM #invoice_extraction_item_source)
   OR EXISTS (
       SELECT 1 FROM #invoice_extraction_item_source AS i
       LEFT JOIN @source AS s ON s.extraction_id = i.extraction_id
       WHERE s.extraction_id IS NULL OR i.item_number IS NULL OR i.item_number < 1
          OR i.fields IS NULL OR LEFT(LTRIM(i.fields), 1) <> N'{'
   )
   OR EXISTS (
       SELECT 1 FROM @source AS s
       CROSS APPLY (SELECT JSON_VALUE(s.payload, '$.item_projection') AS mode_name,
                           TRY_CONVERT(bigint, JSON_VALUE(s.payload, '$.item_count')) AS expected) AS p
       CROSS APPLY (SELECT COUNT_BIG(*) AS actual, MAX(i.item_number) AS last_item,
                           COUNT_BIG(DISTINCT i.item_number) AS unique_items
                    FROM #invoice_extraction_item_source AS i WHERE i.extraction_id = s.extraction_id) AS n
       WHERE p.expected IS NULL OR p.expected <> n.actual OR n.actual <> n.unique_items
          OR p.mode_name IS NULL OR p.mode_name NOT IN (N'projected_items', N'empty_items', N'unsupported_template', N'incomplete_items')
          OR (p.mode_name = N'projected_items' AND (n.actual = 0 OR n.last_item <> n.actual))
          OR (p.mode_name <> N'projected_items' AND n.actual <> 0)
          OR (p.mode_name = N'empty_items' AND COALESCE(JSON_QUERY(s.payload, '$.extracted_info'), N'') NOT IN (N'[]', N'{}'))
   )
    THROW 50004, 'Incomplete or inconsistent invoice item snapshot.', 1;

MERGE mirror.invoice_extraction_items WITH (HOLDLOCK) AS target
USING #invoice_extraction_item_source AS source
    ON target.extraction_id = source.extraction_id AND target.item_number = source.item_number
WHEN MATCHED AND target.fields COLLATE Latin1_General_100_BIN2
    <> source.fields COLLATE Latin1_General_100_BIN2 THEN
    UPDATE SET
        Codigo_Item = source.Codigo_Item,
        Descripcion = source.Descripcion,
        Cantidad = source.Cantidad,
        Precio_Unitario = source.Precio_Unitario,
        Importe_Total = source.Importe_Total,
        Numero_Factura = source.Numero_Factura,
        Fecha_Factura = source.Fecha_Factura,
        Emisor = source.Emisor,
        Receptor = source.Receptor,
        RFC_Emisor = source.RFC_Emisor,
        Subtotal = source.Subtotal,
        IVA = source.IVA,
        Total_Factura = source.Total_Factura,
        Moneda = source.Moneda,
        fields = source.fields
WHEN NOT MATCHED BY TARGET THEN
    INSERT (extraction_id, item_number, fields, Codigo_Item, Descripcion, Cantidad, Precio_Unitario, Importe_Total, Numero_Factura, Fecha_Factura, Emisor, Receptor, RFC_Emisor, Subtotal, IVA, Total_Factura, Moneda)
    VALUES (source.extraction_id, source.item_number, source.fields,
            source.Codigo_Item, source.Descripcion, source.Cantidad, source.Precio_Unitario, source.Importe_Total, source.Numero_Factura, source.Fecha_Factura, source.Emisor, source.Receptor, source.RFC_Emisor, source.Subtotal, source.IVA, source.Total_Factura, source.Moneda);

-- First publication and identical retries require only the normal writer grants.
-- A real shrink still requires DELETE and rolls back the transaction if denied.
SELECT old_item.extraction_id, old_item.item_number
INTO #obsolete_invoice_items
FROM mirror.invoice_extraction_items AS old_item WITH (UPDLOCK, HOLDLOCK)
JOIN @source AS s ON s.extraction_id = old_item.extraction_id
WHERE JSON_VALUE(s.payload, '$.item_projection') IN (N'projected_items', N'empty_items')
  AND NOT EXISTS (
      SELECT 1 FROM #invoice_extraction_item_source AS i
      WHERE i.extraction_id = old_item.extraction_id AND i.item_number = old_item.item_number
  );

IF EXISTS (SELECT 1 FROM #obsolete_invoice_items)
    DELETE old_item
    FROM mirror.invoice_extraction_items AS old_item
    JOIN #obsolete_invoice_items AS obsolete
      ON obsolete.extraction_id = old_item.extraction_id AND obsolete.item_number = old_item.item_number;

IF EXISTS (
    SELECT 1 FROM #invoice_extraction_item_source AS source
    LEFT JOIN mirror.invoice_extraction_items AS target
        ON target.extraction_id = source.extraction_id AND target.item_number = source.item_number
    WHERE target.extraction_id IS NULL OR target.fields COLLATE Latin1_General_100_BIN2
        <> source.fields COLLATE Latin1_General_100_BIN2
)
    THROW 50002, 'Azure invoice extraction item verification failed.', 1;
{% endmacro %}

{% macro publish_azure_reconciliation_mirror(stage) %}
  {% if target.name != 'azure_mirror' %}
    {{ exceptions.raise_compiler_error('Azure reconciliation publication requires the azure_mirror target.') }}
  {% endif %}
  {% if stage == 'invoices' %}
    {% call statement('publish_invoices', auto_begin=False) %}
      SET XACT_ABORT ON;
      BEGIN TRANSACTION;
      DECLARE @snapshot nvarchar(max) = {{ azure_mirror_payload() }};
      DECLARE @payloads nvarchar(max) = JSON_QUERY(@snapshot, '$.extractions');
      {{ azure_invoice_extractions_sql() }}
      SET @payloads = JSON_QUERY(@snapshot, '$.items');
      {{ azure_invoice_items_sql() }}
      COMMIT TRANSACTION;
    {% endcall %}
  {% elif stage == 'runs' %}
    {% call statement('publish_runs', auto_begin=False) %}
      SET XACT_ABORT ON;
      BEGIN TRANSACTION;
      DECLARE @snapshot nvarchar(max) = {{ azure_mirror_payload() }};
      SELECT * INTO #reconciliation_mirror_source
      FROM OPENJSON(@snapshot) WITH (
        run_id uniqueidentifier '$.id',
        finished_at datetimeoffset(7) '$.finished_at',
        matched int '$.matched',
        review int '$.review',
        pending int '$.pending',
        unidentified int '$.unidentified',
        outcomes nvarchar(max) '$.outcomes' AS JSON,
        is_test bit '$.is_test',
        mirror_version bigint '$.mirror_version'
      );
      MERGE mirror.reconciliation_runs WITH (HOLDLOCK) AS target
      USING #reconciliation_mirror_source AS source ON target.run_id = source.run_id
      WHEN MATCHED AND target.is_test = source.is_test AND target.mirror_version <= source.mirror_version THEN
        UPDATE SET outcomes = source.outcomes, mirror_version = source.mirror_version,
                   matched = source.matched, review = source.review,
                   pending = source.pending, unidentified = source.unidentified
      WHEN NOT MATCHED BY TARGET THEN
        INSERT (run_id, finished_at, matched, review, pending, unidentified, outcomes, is_test, mirror_version)
        VALUES (source.run_id, source.finished_at, source.matched, source.review, source.pending,
                source.unidentified, source.outcomes, source.is_test, source.mirror_version);
      IF EXISTS (
        SELECT 1 FROM #reconciliation_mirror_source AS source
        LEFT JOIN mirror.reconciliation_runs AS target ON target.run_id = source.run_id
        WHERE target.run_id IS NULL OR target.is_test <> source.is_test
          OR target.mirror_version <> source.mirror_version OR target.matched <> source.matched
          OR target.review <> source.review OR target.pending <> source.pending
          OR target.unidentified <> source.unidentified
          OR target.outcomes COLLATE Latin1_General_100_BIN2 <> source.outcomes COLLATE Latin1_General_100_BIN2
      )
        THROW 50003, 'Azure reconciliation run mirror verification failed.', 1;
      COMMIT TRANSACTION;
    {% endcall %}
  {% else %}
    {{ exceptions.raise_compiler_error('Unknown Azure reconciliation publication stage.') }}
  {% endif %}
{% endmacro %}
