{#
  Natural keys of the ERP tables, so nothing is stored twice however often the procedures or scripts run.
  Idempotent: adds only what is missing (fresh databases get the same keys from sql/conciliacion_pagos/01_crear_base_y_datos.sql).
  Runs first inside crear_procedimientos_erp; alone:
      dbt run-operation crear_llaves_erp --target erp

    ap.proveedores          PK proveedor_id · UNIQUE (ruc)
    ap.cuentas_bancarias    PK cuenta_id    · UNIQUE (numero_cuenta)
    ap.facturas             PK factura_id   · UNIQUE (proveedor_id, numero)
    ap.movimientos_bancarios PK movimiento_id · UNIQUE (cuenta_id, fecha, tipo, monto, clave_movimiento)
                            clave_movimiento = the bank reference, or the description when the bank gives none
    ap.pagos                PK pago_id      · UNIQUE (factura_id, fecha_pago, monto, clave_pago)
                            clave_pago = the payment reference, or the method when there is none;
                            UNIQUE (movimiento_id) when linked to a movement
#}
{% macro crear_llaves_erp() %}
{% set movements = source('erp', 'movimientos_bancarios').include(database=false) %}
{% set payments = source('erp', 'pagos').include(database=false) %}
{% set statements = [
    "IF COL_LENGTH('" ~ movements ~ "', 'clave_movimiento') IS NULL
         ALTER TABLE " ~ movements ~ " ADD clave_movimiento AS
             (CASE WHEN referencia <> N'' THEN referencia ELSE LEFT(descripcion, 200) END) PERSISTED",
    "IF NOT EXISTS (SELECT 1 FROM sys.key_constraints WHERE name = 'uq_movimientos_natural')
         ALTER TABLE " ~ movements ~ " ADD CONSTRAINT uq_movimientos_natural
             UNIQUE (cuenta_id, fecha, tipo, monto, clave_movimiento)",
    "IF COL_LENGTH('" ~ payments ~ "', 'clave_pago') IS NULL
         ALTER TABLE " ~ payments ~ " ADD clave_pago AS (CASE WHEN referencia <> N'' THEN referencia ELSE metodo END) PERSISTED",
    "IF NOT EXISTS (SELECT 1 FROM sys.key_constraints WHERE name = 'uq_pagos_natural')
         ALTER TABLE " ~ payments ~ " ADD CONSTRAINT uq_pagos_natural UNIQUE (factura_id, fecha_pago, monto, clave_pago)",
    "IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ux_pagos_movimiento')
         CREATE UNIQUE INDEX ux_pagos_movimiento ON " ~ payments ~ " (movimiento_id) WHERE movimiento_id IS NOT NULL",
] %}
{% for statement in statements %}
    {% do run_query("SET ANSI_NULLS ON; SET QUOTED_IDENTIFIER ON; " ~ statement) %}
{% endfor %}
{{ log("Llaves naturales del ERP verificadas en " ~ target.database, info=True) }}
{% endmacro %}
