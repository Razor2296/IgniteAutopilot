/* Ignite · 01 · Base de cuentas por pagar (SQL Server): IgniteConciliacion, esquema ap.

   Cinco tablas relacionadas (el ERP, escritas por los procedimientos ap.usp_* que genera dbt):
     ap.proveedores ─< ap.facturas ─< ap.pagos >─ ap.movimientos_bancarios >─ ap.cuentas_bancarias

   Los objetos del reporte (vistas rpt.*) y los procedimientos los genera dbt:
     dbt seed / dbt build --target erp          → rpt.stg_*, rpt.int_cruce_conciliacion, rpt.rpt_*
     dbt run-operation crear_procedimientos_erp  → ap.usp_*

   Los datos de ejemplo cubren cada resultado: conciliada por referencia, por monto + proveedor,
   pendiente y pago sin identificar. Idempotente: vuelve a ejecutarlo para reiniciar el ejemplo.
   Every table has its primary key and its natural key (UNIQUE), so nothing is stored twice; an existing
   database gets the same keys with `dbt run-operation crear_llaves_erp --target erp`. */

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;  -- required by the computed column and the filtered index (sqlcmd starts with it OFF)
GO
IF DB_ID(N'IgniteConciliacion') IS NULL
    CREATE DATABASE IgniteConciliacion;
GO
USE IgniteConciliacion;
GO
IF SCHEMA_ID(N'ap') IS NULL
    EXEC (N'CREATE SCHEMA ap');
GO

DROP VIEW IF EXISTS ap.vw_movimientos_para_conciliar;
DROP VIEW IF EXISTS ap.vw_facturas_para_conciliar;
DROP TABLE IF EXISTS ap.pagos;
DROP TABLE IF EXISTS ap.movimientos_bancarios;
DROP TABLE IF EXISTS ap.facturas;
DROP TABLE IF EXISTS ap.cuentas_bancarias;
DROP TABLE IF EXISTS ap.proveedores;
GO

CREATE TABLE ap.proveedores (
    proveedor_id     INT IDENTITY(1, 1) CONSTRAINT pk_proveedores PRIMARY KEY,
    ruc              CHAR(11)       NOT NULL CONSTRAINT uq_proveedores_ruc UNIQUE,
    razon_social     NVARCHAR(200)  NOT NULL,
    email            NVARCHAR(200)  NULL,
    banco            NVARCHAR(60)   NULL,
    cuenta_bancaria  NVARCHAR(40)   NULL,
    activo           BIT            NOT NULL CONSTRAINT df_proveedores_activo DEFAULT 1,
    creado_en        DATETIME2(0)   NOT NULL CONSTRAINT df_proveedores_creado DEFAULT SYSDATETIME(),
    CONSTRAINT ck_proveedores_ruc CHECK (ruc NOT LIKE '%[^0-9]%')
);

CREATE TABLE ap.cuentas_bancarias (
    cuenta_id      INT IDENTITY(1, 1) CONSTRAINT pk_cuentas PRIMARY KEY,
    banco          NVARCHAR(60)  NOT NULL,
    numero_cuenta  NVARCHAR(40)  NOT NULL CONSTRAINT uq_cuentas_numero UNIQUE,
    moneda         CHAR(3)       NOT NULL CONSTRAINT ck_cuentas_moneda CHECK (moneda IN ('PEN', 'USD')),
    titular        NVARCHAR(200) NOT NULL
);

CREATE TABLE ap.facturas (
    factura_id         INT IDENTITY(1, 1) CONSTRAINT pk_facturas PRIMARY KEY,
    proveedor_id       INT            NOT NULL CONSTRAINT fk_facturas_proveedor REFERENCES ap.proveedores (proveedor_id),
    numero             NVARCHAR(20)   NOT NULL,
    fecha_emision      DATE           NOT NULL,
    fecha_vencimiento  DATE           NOT NULL,
    moneda             CHAR(3)        NOT NULL CONSTRAINT ck_facturas_moneda CHECK (moneda IN ('PEN', 'USD')),
    subtotal           DECIMAL(18, 2) NOT NULL,
    igv                DECIMAL(18, 2) NOT NULL,
    total              AS (subtotal + igv) PERSISTED,
    estado             NVARCHAR(20)   NOT NULL CONSTRAINT df_facturas_estado DEFAULT N'pendiente',
    CONSTRAINT uq_facturas_proveedor_numero UNIQUE (proveedor_id, numero),
    CONSTRAINT ck_facturas_estado CHECK (estado IN (N'pendiente', N'parcial', N'pagada', N'anulada')),
    CONSTRAINT ck_facturas_fechas CHECK (fecha_vencimiento >= fecha_emision)
);

CREATE TABLE ap.movimientos_bancarios (
    movimiento_id  INT IDENTITY(1, 1) CONSTRAINT pk_movimientos PRIMARY KEY,
    cuenta_id      INT            NOT NULL CONSTRAINT fk_movimientos_cuenta REFERENCES ap.cuentas_bancarias (cuenta_id),
    fecha          DATE           NOT NULL,
    descripcion    NVARCHAR(300)  NOT NULL,
    referencia     NVARCHAR(60)   NOT NULL CONSTRAINT df_movimientos_ref DEFAULT N'',
    monto          DECIMAL(18, 2) NOT NULL CONSTRAINT ck_movimientos_monto CHECK (monto > 0),
    tipo           NVARCHAR(10)   NOT NULL CONSTRAINT ck_movimientos_tipo CHECK (tipo IN (N'ingreso', N'egreso')),
    conciliado     BIT            NOT NULL CONSTRAINT df_movimientos_conciliado DEFAULT 0,
    -- natural key: the bank reference, or the description when the bank gives none
    clave_movimiento AS (CASE WHEN referencia <> N'' THEN referencia ELSE LEFT(descripcion, 200) END) PERSISTED,
    CONSTRAINT uq_movimientos_natural UNIQUE (cuenta_id, fecha, tipo, monto, clave_movimiento)
);

CREATE TABLE ap.pagos (
    pago_id        INT IDENTITY(1, 1) CONSTRAINT pk_pagos PRIMARY KEY,
    factura_id     INT            NOT NULL CONSTRAINT fk_pagos_factura REFERENCES ap.facturas (factura_id),
    movimiento_id  INT            NULL CONSTRAINT fk_pagos_movimiento REFERENCES ap.movimientos_bancarios (movimiento_id),
    fecha_pago     DATE           NOT NULL,
    monto          DECIMAL(18, 2) NOT NULL CONSTRAINT ck_pagos_monto CHECK (monto > 0),
    metodo         NVARCHAR(30)   NOT NULL,
    referencia     NVARCHAR(60)   NOT NULL CONSTRAINT df_pagos_ref DEFAULT N'',
    estado         NVARCHAR(20)   NOT NULL CONSTRAINT ck_pagos_estado CHECK (estado IN (N'programado', N'ejecutado', N'conciliado')),
    -- natural key: the payment reference, or the method when there is none
    clave_pago     AS (CASE WHEN referencia <> N'' THEN referencia ELSE metodo END) PERSISTED,
    CONSTRAINT uq_pagos_natural UNIQUE (factura_id, fecha_pago, monto, clave_pago)
);
CREATE UNIQUE INDEX ux_pagos_movimiento ON ap.pagos (movimiento_id) WHERE movimiento_id IS NOT NULL;
CREATE INDEX ix_facturas_estado ON ap.facturas (estado);
CREATE INDEX ix_movimientos_fecha ON ap.movimientos_bancarios (fecha) INCLUDE (monto, referencia);
GO

INSERT INTO ap.proveedores (ruc, razon_social, email, banco, cuenta_bancaria) VALUES
    ('20555123456', N'Distribuidora Andina SAC', N'cobranzas@andina.pe',  N'BCP',        N'193-2233445-0-11'),
    ('20123456789', N'Ferreteria Lima SAC',      N'facturas@ferrelima.pe', N'Interbank',  N'200-3001122334'),
    ('20601234567', N'Tecnologia Pacifico SAC',  N'pagos@tecpacifico.pe',  N'BBVA',       N'0011-0456-0200112233'),
    ('20488877766', N'Logistica Sur EIRL',       N'admin@logsur.pe',       N'BCP',        N'215-9988776-0-55'),
    ('20333444555', N'Papeleria Central SAC',    N'ventas@papcentral.pe',  N'Scotiabank', N'000-7766554');

INSERT INTO ap.cuentas_bancarias (banco, numero_cuenta, moneda, titular) VALUES
    (N'BCP',  N'191-1234567-0-01',     'PEN', N'Ignite Labs EIRL'),
    (N'BBVA', N'0011-0123-0100045678', 'USD', N'Ignite Labs EIRL');

INSERT INTO ap.facturas (proveedor_id, numero, fecha_emision, fecha_vencimiento, moneda, subtotal, igv, estado) VALUES
    (1, N'F001-000888', '2026-11-03', '2026-11-18', 'PEN', 1983.05, 356.95, N'pendiente'),  -- arrives by email + voucher
    (2, N'F001-000777', '2026-11-04', '2026-12-04', 'PEN', 1059.66, 190.74, N'pendiente'),  -- processed in Ignite API, not paid yet
    (3, N'E001-000123', '2026-10-28', '2026-11-12', 'PEN', 4000.00, 720.00, N'pagada'),     -- paid, movement quotes the number
    (4, N'F002-004512', '2026-10-30', '2026-11-14', 'PEN',  850.00, 153.00, N'pendiente'),  -- paid, movement without the number
    (5, N'F001-000045', '2026-11-01', '2026-12-01', 'PEN',  300.00,  54.00, N'pendiente');  -- pending

INSERT INTO ap.movimientos_bancarios (cuenta_id, fecha, descripcion, referencia, monto, tipo) VALUES
    (1, '2026-11-04', N'TRANSF. A DISTRIBUIDORA ANDINA SAC - PAGO F001-000888', N'7781234', 2340.00, N'egreso'),
    (1, '2026-10-29', N'PAGO PROVEEDOR TECNOLOGIA PACIFICO E001-000123',        N'6650021', 4720.00, N'egreso'),
    (1, '2026-10-31', N'TRANSF. LOGISTICA SUR EIRL',                            N'6659912', 1003.00, N'egreso'),
    (1, '2026-11-02', N'COMISION MANTENIMIENTO DE CUENTA',                      N'',          25.00, N'egreso'),
    (1, '2026-11-01', N'ABONO CLIENTE NOVA RETAIL',                             N'5521001', 5000.00, N'ingreso');

INSERT INTO ap.pagos (factura_id, movimiento_id, fecha_pago, monto, metodo, referencia, estado) VALUES
    (3, 2,    '2026-10-29', 4720.00, N'transferencia', N'6650021', N'conciliado'),
    (4, 3,    '2026-10-31', 1003.00, N'transferencia', N'6659912', N'ejecutado'),
    (1, NULL, '2026-11-04', 2340.00, N'transferencia', N'',        N'programado');
GO

SELECT 'proveedores' AS tabla, COUNT(*) AS filas FROM ap.proveedores
UNION ALL SELECT 'cuentas_bancarias', COUNT(*) FROM ap.cuentas_bancarias
UNION ALL SELECT 'facturas', COUNT(*) FROM ap.facturas
UNION ALL SELECT 'movimientos_bancarios', COUNT(*) FROM ap.movimientos_bancarios
UNION ALL SELECT 'pagos', COUNT(*) FROM ap.pagos;
GO
