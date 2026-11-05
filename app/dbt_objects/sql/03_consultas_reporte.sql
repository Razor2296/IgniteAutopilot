/* Ignite · 03 · Consultas directas al reporte de conciliación (objetos rpt.* generados por dbt).
   Selecciona un bloque y F5 en SSMS. */
USE IgniteConciliacion;
GO

-- 1. Reporte completo
SELECT resultado, criterio, proveedor, factura, fecha_emision, fecha_vencimiento, moneda, total,
       fecha_pago_banco, monto_banco, referencia_banco, detalle_banco, dias_hasta_pago, dias_vencida, saldo_pendiente
FROM rpt.rpt_conciliacion
ORDER BY orden, proveedor, factura;

-- 2. Resumen por resultado
SELECT * FROM rpt.rpt_resumen_conciliacion ORDER BY resultado;

-- 3. Solo lo conciliado y con qué criterio
SELECT proveedor, factura, total, fecha_pago_banco, referencia_banco, criterio, dias_hasta_pago
FROM rpt.rpt_conciliacion
WHERE resultado = 'CONCILIADA'
ORDER BY fecha_pago_banco DESC;

-- 4. Lo que falta pagar, lo más urgente primero
SELECT proveedor, factura, fecha_vencimiento, dias_para_vencer, situacion, moneda, total
FROM rpt.rpt_facturas_por_vencer
ORDER BY dias_para_vencer;

-- 5. Pagos que salieron del banco sin factura
SELECT fecha_pago_banco, monto_banco, referencia_banco, detalle_banco, banco, numero_cuenta
FROM rpt.rpt_conciliacion
WHERE resultado = 'PAGO SIN IDENTIFICAR';

-- 6. Antigüedad de saldos por proveedor
SELECT * FROM rpt.rpt_antiguedad_saldos ORDER BY total_pendiente DESC;

-- 7. Conciliación por mes de emisión
SELECT FORMAT(fecha_emision, 'yyyy-MM') AS mes,
       SUM(CASE WHEN resultado = 'CONCILIADA' THEN 1 ELSE 0 END) AS conciliadas,
       SUM(CASE WHEN resultado <> 'CONCILIADA' THEN 1 ELSE 0 END) AS sin_pagar,
       SUM(total) AS facturado, SUM(saldo_pendiente) AS pendiente
FROM rpt.rpt_conciliacion
WHERE factura IS NOT NULL
GROUP BY FORMAT(fecha_emision, 'yyyy-MM')
ORDER BY mes;

-- 8. Un proveedor (cambia el RUC)
DECLARE @ruc CHAR(11) = '20555123456';
SELECT resultado, factura, fecha_emision, total, fecha_pago_banco, monto_banco, referencia_banco, saldo_pendiente
FROM rpt.rpt_conciliacion
WHERE ruc = @ruc
ORDER BY fecha_emision;

-- 9. Conciliar: vista previa y aplicar
EXEC ap.usp_conciliar @aplicar = 0;
-- EXEC ap.usp_conciliar @aplicar = 1;
