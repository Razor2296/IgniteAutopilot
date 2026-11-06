/* Ignite · 02 · Ejemplo: llega nueva facturación y se concilia (requiere dbt build + crear_procedimientos_erp).
   1. Proveedor nuevo y tres facturas en lote (JSON, como las extrae Ignite API); una con RUC inválido para ver el error
   2. Egresos del banco que las pagan (uno repetido a propósito: no se duplica)
   3. Vista previa de la conciliación y luego aplicarla
   Se puede ejecutar varias veces: cada tabla tiene llave primaria y llave natural (UNIQUE), y los procedimientos buscan
   por esa llave antes de insertar, así que no duplican proveedores, facturas, movimientos ni pagos. En una segunda
   ejecución el pago de F001-002201 responde el error 50042 (ya está pagada): es el bloqueo del duplicado, no una falla. */
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO
USE IgniteConciliacion;
GO

EXEC ap.usp_registrar_proveedor @ruc = '20777666555', @razon_social = N'Servicios Cloud Andes SAC',
     @email = N'billing@cloudandes.pe', @banco = N'BCP', @cuenta_bancaria = N'193-5566778-0-22';

EXEC ap.usp_registrar_facturas_lote @facturas = N'[
  {"ruc":"20777666555","razon_social":"Servicios Cloud Andes SAC","numero":"F001-002201","fecha_emision":"2026-11-05","total":3540.00},
  {"ruc":"20555123456","razon_social":"Distribuidora Andina SAC","numero":"F001-000901","fecha_emision":"2026-11-05","subtotal":500.00,"igv":90.00},
  {"ruc":"20333444555","razon_social":"Papeleria Central SAC","numero":"F001-000052","fecha_emision":"2026-11-06","total":236.00,"fecha_vencimiento":"2026-11-20"},
  {"ruc":"123","razon_social":"RUC inválido SAC","numero":"F001-1","fecha_emision":"2026-11-06","total":10}
]';

EXEC ap.usp_registrar_movimiento @numero_cuenta = N'191-1234567-0-01', @fecha = '2026-11-06',
     @descripcion = N'TRANSF. SERVICIOS CLOUD ANDES F001-002201', @referencia = N'7790011', @monto = 3540.00;
EXEC ap.usp_registrar_movimiento @numero_cuenta = N'191-1234567-0-01', @fecha = '2026-11-07',
     @descripcion = N'PAGO DISTRIBUIDORA ANDINA', @referencia = N'7790345', @monto = 590.00;
EXEC ap.usp_registrar_movimiento @numero_cuenta = N'191-1234567-0-01', @fecha = '2026-11-07',
     @descripcion = N'PAGO DISTRIBUIDORA ANDINA', @referencia = N'7790345', @monto = 590.00;   -- repetido: no se inserta

EXEC ap.usp_registrar_pago @ruc = '20777666555', @numero_factura = N'F001-002201', @fecha_pago = '2026-11-06', @monto = 3540.00;
    -- second run: 50042, the payment would exceed the invoice total (duplicate refused)

EXEC ap.usp_conciliar @aplicar = 0;   -- vista previa
EXEC ap.usp_conciliar @aplicar = 1;   -- vincula pagos, marca movimientos conciliados y facturas pagadas
