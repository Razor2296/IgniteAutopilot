{#
  Creates (or updates) the ERP stored procedures that register new invoicing and apply the reconciliation.
  Run after `dbt build --target erp` (usp_conciliar reads the dbt models in the report schema):

      dbt run-operation crear_procedimientos_erp --target erp

    ap.usp_registrar_proveedor       supplier by RUC (insert or update)
    ap.usp_registrar_factura         invoice (creates the supplier when new; subtotal+IGV or only the total)
    ap.usp_registrar_facturas_lote   many invoices from JSON (what Ignite API / Autopilot extract)
    ap.usp_registrar_movimiento      bank movement, upsert by its natural key (same movement twice = one row)
    ap.usp_registrar_pago            scheduled or executed payment, upsert by its natural key; refuses a payment that
                                     would exceed the invoice total (a duplicate under another reference)
  Every procedure is idempotent: it looks the row up by its natural key under UPDLOCK + HOLDLOCK before inserting.
  The keys themselves are created first (crear_llaves_erp).
    ap.usp_anular_factura            cancels an unpaid invoice
    ap.usp_conciliar                 preview (@aplicar = 0) or apply (@aplicar = 1) the reconciliation; payments dated after
                                     today are left for review unless @permitir_fechas_futuras = 1
#}
{% macro crear_procedimientos_erp() %}
{% do crear_llaves_erp() %}
{% set procedures = adapter.quote(source('erp', 'proveedores').schema) %}
{% set tolerancia = var('tolerancia_monto') %}

{% set proveedor %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_registrar_proveedor
    @ruc CHAR(11), @razon_social NVARCHAR(200), @email NVARCHAR(200) = NULL, @banco NVARCHAR(60) = NULL,
    @cuenta_bancaria NVARCHAR(40) = NULL, @proveedor_id INT = NULL OUTPUT
AS
BEGIN
    SET NOCOUNT ON;
    IF @ruc IS NULL OR LEN(@ruc) <> 11 OR @ruc LIKE '%[^0-9]%'
        THROW 50001, N'El RUC debe tener 11 dígitos.', 1;
    IF NULLIF(LTRIM(RTRIM(@razon_social)), N'') IS NULL
        THROW 50002, N'La razón social es obligatoria.', 1;
    SELECT @proveedor_id = proveedor_id FROM {{ source('erp', 'proveedores') }} WHERE ruc = @ruc;
    IF @proveedor_id IS NULL
    BEGIN
        INSERT INTO {{ source('erp', 'proveedores') }} (ruc, razon_social, email, banco, cuenta_bancaria)
        VALUES (@ruc, @razon_social, @email, @banco, @cuenta_bancaria);
        SET @proveedor_id = SCOPE_IDENTITY();
    END
    ELSE
        UPDATE {{ source('erp', 'proveedores') }}
        SET razon_social = @razon_social, email = COALESCE(@email, email), banco = COALESCE(@banco, banco),
            cuenta_bancaria = COALESCE(@cuenta_bancaria, cuenta_bancaria), activo = 1
        WHERE proveedor_id = @proveedor_id;
END
{% endset %}

{% set factura %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_registrar_factura
    @ruc CHAR(11), @razon_social NVARCHAR(200), @numero NVARCHAR(20), @fecha_emision DATE,
    @fecha_vencimiento DATE = NULL, @moneda CHAR(3) = 'PEN', @subtotal DECIMAL(18, 2) = NULL,
    @igv DECIMAL(18, 2) = NULL, @total DECIMAL(18, 2) = NULL, @tasa_igv DECIMAL(5, 4) = 0.18,
    @factura_id INT = NULL OUTPUT, @accion NVARCHAR(40) = NULL OUTPUT
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    SET @numero = UPPER(LTRIM(RTRIM(@numero)));
    IF NULLIF(@numero, N'') IS NULL THROW 50010, N'El número de factura es obligatorio.', 1;
    IF @subtotal IS NULL AND @total IS NULL THROW 50011, N'Indica el subtotal o el total de la factura.', 1;
    IF @subtotal IS NULL
    BEGIN
        SET @subtotal = ROUND(@total / (1 + @tasa_igv), 2);
        SET @igv = @total - @subtotal;
    END
    SET @igv = COALESCE(@igv, ROUND(@subtotal * @tasa_igv, 2));
    IF @subtotal <= 0 OR @igv < 0 THROW 50012, N'Montos inválidos: subtotal mayor que 0 e IGV no negativo.', 1;
    SET @fecha_vencimiento = COALESCE(@fecha_vencimiento, DATEADD(DAY, 30, @fecha_emision));

    BEGIN TRANSACTION;
        DECLARE @proveedor_id INT, @estado NVARCHAR(20);
        EXEC {{ procedures }}.usp_registrar_proveedor @ruc = @ruc, @razon_social = @razon_social, @proveedor_id = @proveedor_id OUTPUT;
        SELECT @factura_id = factura_id, @estado = estado
        FROM {{ source('erp', 'facturas') }} WITH (UPDLOCK, HOLDLOCK)
        WHERE proveedor_id = @proveedor_id AND numero = @numero;
        IF @factura_id IS NULL
        BEGIN
            INSERT INTO {{ source('erp', 'facturas') }} (proveedor_id, numero, fecha_emision, fecha_vencimiento, moneda, subtotal, igv)
            VALUES (@proveedor_id, @numero, @fecha_emision, @fecha_vencimiento, @moneda, @subtotal, @igv);
            SET @factura_id = SCOPE_IDENTITY();
            SET @accion = N'creada';
        END
        ELSE IF @estado IN (N'pagada', N'anulada')
            SET @accion = N'sin cambios (' + @estado + N')';
        ELSE
        BEGIN
            UPDATE {{ source('erp', 'facturas') }}
            SET fecha_emision = @fecha_emision, fecha_vencimiento = @fecha_vencimiento, moneda = @moneda,
                subtotal = @subtotal, igv = @igv
            WHERE factura_id = @factura_id;
            SET @accion = N'actualizada';
        END
    COMMIT TRANSACTION;
END
{% endset %}

{% set lote %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_registrar_facturas_lote
    @facturas NVARCHAR(MAX)
AS
BEGIN
    SET NOCOUNT ON;
    IF ISJSON(@facturas) <> 1 THROW 50020, N'@facturas debe ser un arreglo JSON.', 1;
    DECLARE @resultado TABLE (numero NVARCHAR(20), ruc CHAR(11), factura_id INT NULL, accion NVARCHAR(40), error NVARCHAR(400) NULL);
    DECLARE @ruc CHAR(11), @razon NVARCHAR(200), @numero NVARCHAR(20), @emision DATE, @vence DATE, @moneda CHAR(3),
            @subtotal DECIMAL(18, 2), @igv DECIMAL(18, 2), @total DECIMAL(18, 2), @id INT, @accion NVARCHAR(40);
    DECLARE lote CURSOR LOCAL FAST_FORWARD FOR
        SELECT ruc, razon_social, numero, fecha_emision, fecha_vencimiento, COALESCE(moneda, 'PEN'), subtotal, igv, total
        FROM OPENJSON(@facturas) WITH (
            ruc CHAR(11) '$.ruc', razon_social NVARCHAR(200) '$.razon_social', numero NVARCHAR(20) '$.numero',
            fecha_emision DATE '$.fecha_emision', fecha_vencimiento DATE '$.fecha_vencimiento', moneda CHAR(3) '$.moneda',
            subtotal DECIMAL(18, 2) '$.subtotal', igv DECIMAL(18, 2) '$.igv', total DECIMAL(18, 2) '$.total');
    OPEN lote;
    FETCH NEXT FROM lote INTO @ruc, @razon, @numero, @emision, @vence, @moneda, @subtotal, @igv, @total;
    WHILE @@FETCH_STATUS = 0
    BEGIN
        BEGIN TRY
            SELECT @id = NULL, @accion = NULL;
            EXEC {{ procedures }}.usp_registrar_factura @ruc = @ruc, @razon_social = @razon, @numero = @numero, @fecha_emision = @emision,
                 @fecha_vencimiento = @vence, @moneda = @moneda, @subtotal = @subtotal, @igv = @igv, @total = @total,
                 @factura_id = @id OUTPUT, @accion = @accion OUTPUT;
            INSERT INTO @resultado VALUES (@numero, @ruc, @id, @accion, NULL);
        END TRY
        BEGIN CATCH
            IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
            INSERT INTO @resultado VALUES (@numero, @ruc, NULL, N'error', ERROR_MESSAGE());
        END CATCH;
        FETCH NEXT FROM lote INTO @ruc, @razon, @numero, @emision, @vence, @moneda, @subtotal, @igv, @total;
    END
    CLOSE lote;
    DEALLOCATE lote;
    SELECT numero, ruc, factura_id, accion, error FROM @resultado;
END
{% endset %}

{% set movimiento %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_registrar_movimiento
    @numero_cuenta NVARCHAR(40), @fecha DATE, @descripcion NVARCHAR(300), @monto DECIMAL(18, 2),
    @referencia NVARCHAR(60) = N'', @tipo NVARCHAR(10) = N'egreso', @movimiento_id INT = NULL OUTPUT,
    @accion NVARCHAR(20) = NULL OUTPUT
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    DECLARE @cuenta_id INT = (SELECT cuenta_id FROM {{ source('erp', 'cuentas_bancarias') }} WHERE numero_cuenta = @numero_cuenta);
    IF @cuenta_id IS NULL THROW 50030, N'La cuenta bancaria no está registrada en {{ source('erp', 'cuentas_bancarias') }}.', 1;
    IF @monto <= 0 THROW 50031, N'El monto debe ser positivo (usa @tipo para ingreso o egreso).', 1;
    IF @tipo NOT IN (N'ingreso', N'egreso') THROW 50032, N'@tipo debe ser ingreso o egreso.', 1;
    SET @referencia = LTRIM(RTRIM(COALESCE(@referencia, N'')));
    SET @descripcion = LTRIM(RTRIM(@descripcion));
    DECLARE @clave NVARCHAR(300) = CASE WHEN @referencia <> N'' THEN @referencia ELSE LEFT(@descripcion, 200) END;
    BEGIN TRANSACTION;
        SET @movimiento_id = NULL;
        SELECT @movimiento_id = movimiento_id FROM {{ source('erp', 'movimientos_bancarios') }} WITH (UPDLOCK, HOLDLOCK)
        WHERE cuenta_id = @cuenta_id AND fecha = @fecha AND tipo = @tipo AND monto = @monto AND clave_movimiento = @clave;
        IF @movimiento_id IS NULL
        BEGIN
            INSERT INTO {{ source('erp', 'movimientos_bancarios') }} (cuenta_id, fecha, descripcion, referencia, monto, tipo)
            VALUES (@cuenta_id, @fecha, @descripcion, @referencia, @monto, @tipo);
            SET @movimiento_id = SCOPE_IDENTITY();
            SET @accion = N'creado';
        END
        ELSE
            SET @accion = N'existente';
    COMMIT TRANSACTION;
END
{% endset %}

{% set pago %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_registrar_pago
    @ruc CHAR(11), @numero_factura NVARCHAR(20), @fecha_pago DATE, @monto DECIMAL(18, 2),
    @metodo NVARCHAR(30) = N'transferencia', @referencia NVARCHAR(60) = N'', @estado NVARCHAR(20) = N'programado',
    @pago_id INT = NULL OUTPUT, @accion NVARCHAR(20) = NULL OUTPUT
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    SET @referencia = LTRIM(RTRIM(COALESCE(@referencia, N'')));
    DECLARE @clave NVARCHAR(60) = CASE WHEN @referencia <> N'' THEN @referencia ELSE @metodo END;
    DECLARE @factura_id INT, @estado_factura NVARCHAR(20), @total DECIMAL(18, 2), @pagado DECIMAL(18, 2);
    BEGIN TRANSACTION;
        SELECT @factura_id = f.factura_id, @estado_factura = f.estado, @total = f.total
        FROM {{ source('erp', 'facturas') }} f WITH (UPDLOCK, HOLDLOCK) JOIN {{ source('erp', 'proveedores') }} p ON p.proveedor_id = f.proveedor_id
        WHERE p.ruc = @ruc AND f.numero = UPPER(LTRIM(RTRIM(@numero_factura)));
        IF @factura_id IS NULL THROW 50040, N'La factura no existe para ese RUC.', 1;
        IF @estado_factura = N'anulada' THROW 50041, N'La factura está anulada.', 1;
        SET @pago_id = NULL;
        SELECT @pago_id = pago_id FROM {{ source('erp', 'pagos') }} WITH (UPDLOCK, HOLDLOCK)
        WHERE factura_id = @factura_id AND fecha_pago = @fecha_pago AND monto = @monto AND clave_pago = @clave;
        IF @pago_id IS NOT NULL
        BEGIN
            UPDATE {{ source('erp', 'pagos') }} SET estado = @estado WHERE pago_id = @pago_id AND estado <> N'conciliado';
            SET @accion = N'existente';
        END
        ELSE
        BEGIN
            SELECT @pagado = COALESCE(SUM(monto), 0) FROM {{ source('erp', 'pagos') }} WHERE factura_id = @factura_id;
            IF @pagado + @monto > @total + {{ tolerancia }}
                THROW 50042, N'El pago supera el saldo de la factura: ya está pagada o es un pago duplicado.', 1;
            INSERT INTO {{ source('erp', 'pagos') }} (factura_id, fecha_pago, monto, metodo, referencia, estado)
            VALUES (@factura_id, @fecha_pago, @monto, @metodo, @referencia, @estado);
            SET @pago_id = SCOPE_IDENTITY();
            SET @accion = N'creado';
        END
    COMMIT TRANSACTION;
END
{% endset %}

{% set anular %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_anular_factura
    @ruc CHAR(11), @numero_factura NVARCHAR(20)
AS
BEGIN
    SET NOCOUNT ON;
    UPDATE f SET estado = N'anulada'
    FROM {{ source('erp', 'facturas') }} f JOIN {{ source('erp', 'proveedores') }} p ON p.proveedor_id = f.proveedor_id
    WHERE p.ruc = @ruc AND f.numero = UPPER(LTRIM(RTRIM(@numero_factura))) AND f.estado <> N'pagada';
    IF @@ROWCOUNT = 0 THROW 50050, N'No se anuló: la factura no existe o ya está pagada.', 1;
END
{% endset %}

{% set conciliar %}
CREATE OR ALTER PROCEDURE {{ procedures }}.usp_conciliar
    @aplicar BIT = 0,
    @permitir_fechas_futuras BIT = 0
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    IF @aplicar = 1
    BEGIN
        DECLARE @cruce TABLE (factura_id INT PRIMARY KEY, movimiento_id INT UNIQUE, fecha DATE, monto DECIMAL(18, 2), referencia NVARCHAR(60));
        INSERT INTO @cruce
        SELECT c.factura_id, c.movimiento_id, m.fecha, m.monto, m.referencia
        FROM {{ ref('int_cruce_conciliacion') }} c
        JOIN {{ source('erp', 'movimientos_bancarios') }} m ON m.movimiento_id = c.movimiento_id
        WHERE c.fecha_futura = 0 OR @permitir_fechas_futuras = 1;

        BEGIN TRANSACTION;
            UPDATE pg SET estado = N'conciliado'
            FROM {{ source('erp', 'pagos') }} pg JOIN @cruce c ON c.factura_id = pg.factura_id AND c.movimiento_id = pg.movimiento_id;

            UPDATE pg SET movimiento_id = c.movimiento_id, fecha_pago = c.fecha, referencia = c.referencia, estado = N'conciliado'
            FROM {{ source('erp', 'pagos') }} pg JOIN @cruce c ON c.factura_id = pg.factura_id
            WHERE pg.movimiento_id IS NULL
              AND pg.pago_id = (SELECT MIN(p2.pago_id) FROM {{ source('erp', 'pagos') }} p2 WHERE p2.factura_id = pg.factura_id AND p2.movimiento_id IS NULL)
              AND NOT EXISTS (SELECT 1 FROM {{ source('erp', 'pagos') }} x WHERE x.movimiento_id = c.movimiento_id);

            INSERT INTO {{ source('erp', 'pagos') }} (factura_id, movimiento_id, fecha_pago, monto, metodo, referencia, estado)
            SELECT c.factura_id, c.movimiento_id, c.fecha, c.monto, N'transferencia', c.referencia, N'conciliado'
            FROM @cruce c
            WHERE NOT EXISTS (SELECT 1 FROM {{ source('erp', 'pagos') }} x WHERE x.movimiento_id = c.movimiento_id);

            UPDATE m SET conciliado = 1 FROM {{ source('erp', 'movimientos_bancarios') }} m JOIN @cruce c ON c.movimiento_id = m.movimiento_id;

            UPDATE f SET estado = N'pagada' FROM {{ source('erp', 'facturas') }} f JOIN @cruce c ON c.factura_id = f.factura_id
            WHERE f.estado IN (N'pendiente', N'parcial');
        COMMIT TRANSACTION;
    END
    SELECT * FROM {{ ref('rpt_conciliacion') }} ORDER BY orden, proveedor, factura;
    SELECT * FROM {{ ref('rpt_resumen_conciliacion') }} ORDER BY resultado_codigo;
END
{% endset %}

{% for statement in [proveedor, factura, lote, movimiento, pago, anular, conciliar] %}
    {% do run_query(statement) %}
{% endfor %}
{{ log("Procedimientos " ~ procedures ~ ".usp_* creados o actualizados en " ~ target.database, info=True) }}
{% endmacro %}
