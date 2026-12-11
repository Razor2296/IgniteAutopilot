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

DECLARE @payloads nvarchar(max) = ?;

SELECT item.extraction_id, item.item_number, item.fields, template.*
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
    Importe_Total nvarchar(max) '$.Importe_Total',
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

IF EXISTS (
    SELECT 1 FROM #invoice_extraction_item_source AS source
    LEFT JOIN mirror.invoice_extraction_items AS target
        ON target.extraction_id = source.extraction_id AND target.item_number = source.item_number
    WHERE target.extraction_id IS NULL OR target.fields COLLATE Latin1_General_100_BIN2
        <> source.fields COLLATE Latin1_General_100_BIN2
)
    THROW 50002, 'Azure invoice extraction item verification failed.', 1;
