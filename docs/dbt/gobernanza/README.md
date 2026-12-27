# Gobernanza de datos de conciliación

**Estado · guía de revisión previa a cualquier migración.** Los metadatos describen el sistema actual. Los objetos en violeta son propuestas que requieren aprobación. Estos diagramas no son scripts de despliegue.

| Pregunta | Documento |
|---|---|
| ¿Dónde se almacena hoy cada dato? | [01 · Estado actual](01_actual.dbml) |
| ¿Cómo relacionar una corrida con sus extracciones y separar las pruebas? | [02 · Diseño propuesto](02_propuesto.dbml) |
| ¿Cuáles son las columnas y relaciones de operación? | [Operación y publicación](../operacion.dbml) |
| ¿Cómo se registra y concilia una factura del ERP? | [Modelo de negocio](../negocio/conciliacion_pagos/00_caso_completo.dbml) |

Abrir cada DBML por separado en un visor local. Los diagramas de gobernanza muestran solo los campos necesarios para revisar las decisiones. Las relaciones entre motores y las de vistas indican linaje lógico. El grupo ERP está separado porque el flujo de publicación no inserta facturas en `ap`.

## Quién responde por cada dato

| Dato | Registro de referencia y clave | Uso de las demás representaciones |
|---|---|---|
| Extracción original | Ignite API · `ignite.extractions.id` | El JSON conserva la respuesta de esa ejecución. Los fragmentos de búsqueda sirven para recuperación semántica. |
| Archivo recibido | Autopilot · `ignite_flow.documents.id` | `sha256` puede ser una huella de bytes o el valor sintético `ignite:<id>`. Conservar la procedencia. |
| Extracción operativa | Autopilot · `ignite_flow.extractions.document_id` | `rows` contiene la versión normalizada. Mantenerla si falta el original, hubo correcciones o la transformación no es reproducible. |
| Decisión y cruce | Autopilot · `reconciliation_runs.id` y `reconciliation_matches.id` en `ignite_flow` | Conservar votos, revisiones y sustituciones. `mirror_version` identifica la versión que se publica. |
| Factura contable | ERP · `ap.facturas.factura_id` | Validar proveedor y número. Una extracción de un PDF no constituye un asiento ni un pago. |
| Pago y movimiento | ERP · `ap.pagos.pago_id` y `ap.movimientos_bancarios.movimiento_id` | El cruce de Autopilot aporta evidencia. Una corrida de prueba no modifica pagos. |
| Cabecera y detalle publicados | Autopilot · `mirror.invoice_extractions` y `mirror.invoice_extraction_items` | Azure SQL recibe una proyección. Una cabecera por extracción y una línea por par `(extraction_id, item_number)`. Mantener el JSON mientras tenga consumidores o requisitos de auditoría. |
| Informes | dbt · vistas de `rpt` y `rpt_conciliacion` | Consultan los registros anteriores. Los seeds sí se materializan como tablas. |

## Contrato de dbt vigente

Las cinco fuentes del ERP, las cinco fuentes de Neon del recorrido principal y las tres vistas de exportación documentan `config.meta.governance` en los [YAML del diccionario](../../../app/dbt_objects/README.md#diccionario-de-datos-de-erp-y-neon). El propietario es el sistema responsable. La clasificación describe el alcance de cada conjunto de datos y no concede acceso.

| Campo | Interpretación |
|---|---|
| `owner` | Sistema que mantiene el dato o la proyección. |
| `role` | Registro financiero, registro operativo, extracción original, copia normalizada o vista de exportación. |
| `grain` | Columnas que identifican una fila dentro del objeto. |
| `scope` | `operacion` para ERP, `mixto` cuando comparten el flujo pruebas y operación, `sin_clasificar` cuando la extracción carece de indicador propio. |

Una vista con `runtime_view` conserva su rol de ejecución. Python orquesta y dbt ejecuta. Los nombres físicos se resuelven desde el proyecto y el YAML. Los bloques SQL de configuración actuales se mantienen. Unificar los valores predeterminados exige revisar también los lectores de configuración y comparar los nombres resueltos antes y después. Conservar la materialización especial `reconciliation_request`.

## Riesgo y diseño propuesto

La vista de resultados de Azure excluye pruebas y cruces sustituidos. Las vistas de facturas y líneas exigen un ID de extracción explícito en un resultado operativo vigente antes de seleccionar la última versión por emisor y factura. Las tablas de auditoría conservan también las pruebas y las extracciones sin vínculo. La ausencia de vínculo no demuestra que una extracción sea de prueba.

### Recuperación histórica en Azure SQL

1. Respaldar las definiciones de las vistas y el JSON original por corrida y versión. Comparar los resultados ordenados de Neon (rol `mirror_outcomes`) con Azure para la misma corrida operativa terminada, publicada y con informe listo. Verificar versión, conteos, orden, número, resultado, puntaje, importes y sustitución. Detenerse ante cualquier discrepancia.
2. Dentro de una transacción explícita, ejecutar [09_recover_invoice_links.sql](../../../app/dbt_objects/sql/conciliacion_pagos/09_recover_invoice_links.sql) por corrida con cuatro parámetros en orden — UUID, versión, JSON original de Azure y JSON verificado de Neon. Solo completar IDs ausentes en resultados vigentes con cabecera en Azure. Conservar los demás campos.
3. Aplicar la definición de `mirror.latest_invoices` de [04_neon_mirror.sql](../../../app/dbt_objects/sql/conciliacion_pagos/04_neon_mirror.sql). Comparar datos de auditoría, versiones, columnas, resultados y líneas únicas. Verificar que cada factura visible tenga vínculo vigente. Simular con reversión antes de confirmar y repetir las verificaciones desde otra conexión.
4. Guardar el estado posterior. Para revertir, comprobar que versiones, JSON y definiciones siguen iguales al estado posterior y restaurar solo la definición modificada y los JSON afectados dentro de una transacción. Si hubo publicaciones posteriores, detenerse y revisar las diferencias.

### Controles de integridad de facturas

Ejecutar con los perfiles de cada entorno desde `app/dbt_objects`. Cada prueba consulta una sola base.

```sh
dbt test --target erp --select tag:invoice_integrity
dbt test --target neon --select tag:invoice_integrity
dbt test --target azure_mirror --select tag:invoice_integrity
```

- El control ERP busca tablas o vistas residuales con el esquema y alias de modelos efímeros del proyecto. Usar el perfil del entorno que se quiere comprobar y una identidad con visibilidad del catálogo. No ejecuta bajas.
- Neon compara los vínculos del resultado con el documento y la corrida de sustitución. Azure comprueba los identificadores presentes en el JSON, las cabeceras y la secuencia de partidas. Una sustitución debe apuntar a otra corrida del mismo ámbito.
- Una alerta agrupa por extracción las diferencias de número, emisor, moneda o total entre líneas. Se ignoran espacios exteriores, mayúsculas y valores vacíos. Diferencias de formato también pueden producir una alerta. Revisar los bloques 8 y 7 de [consultas de Azure](../../../app/dbt_objects/sql/conciliacion_pagos/08_azure_mirror_consultas.sql) y contrastar con el documento original. Las alertas conservan la visibilidad y los datos originales.
- Para comparar los motores, limitar el control a los UUID publicados en Azure. Contrastar versión, ámbito, conteos, resultados por ordinal, importes decimales y pares de extracción y partida con sus campos JSON en Neon. No exigir que las extracciones aún sin publicar existan en Azure.

### Trabajo posterior

1. Conservar por entrada de factura una asociación auditable con la corrida, su versión, su ordinal y la extracción verificada. No modificar los votos históricos. Si falta el ID, verificar la huella real y exigir una coincidencia inequívoca. Ante varios emisores o versiones posibles, dejar pendiente.
2. Publicar la asociación junto con las proyecciones. Una extracción puede pertenecer a varias corridas. La clasificación de prueba pertenece a la corrida. Si falta la asociación, mantener la factura fuera del informe operativo hasta revisarla.
3. Seleccionar primero asociaciones operativas confirmadas, vigentes y no sustituidas. Luego elegir la última versión por emisor y factura. Usar existencia de un vínculo válido para evitar multiplicar líneas. Si una extracción participa en una prueba y en una operación, mostrarla una sola vez por su vínculo operativo.
4. Antes de reducir copias, demostrar que se pueden reconstruir campos, orden, precisión, moneda, correcciones e historial. Para extracciones alternativas sin original de Ignite, conservar la evidencia local y dejar pendiente la publicación del detalle.
5. Definir con cada responsable los plazos de conservación, consumidores, permisos y excepciones. No hay autorización para retirar campos, mover filas o ampliar permisos en esta fase.

## Clasificación histórica de las pruebas E2E

La operación dbt `clasificar_e2e_historico` se aplicó el 26 de diciembre de 2026.
No forma parte del despliegue habitual. Por defecto revierte la transacción.
Cada destino confirma por separado solo con `--args '{apply: true}'`.

En Neon se marcaron cuatro corridas completas con `es_prueba`. En otras dos
se conservaron los documentos ajenos a las pruebas y se marcaron ocho cruces
con `details.legacy_scope = synthetic_e2e`. El resumen histórico conserva los
contadores originales de las corridas mixtas. El resumen vigente usa los
cruces operativos. La exportación incluye `is_test` en cada resultado sintético
de las corridas mixtas. Solo una de estas corridas estaba en Azure SQL.
Sus cinco resultados permanecen en auditoría y uno queda visible en operación.

Las cuatro corridas completas conservan el texto original en la propiedad JSON
`legacy_summary`. La reparación puntual `normalizar_resumen_e2e` verificó las
huellas de los textos originales y restauró la definición de la función de
aprobación dentro de la misma transacción. La operación de clasificación ya
incluye la conversión para las instalaciones que parten del estado inicial.

El control `legacy_source_pair` compara las dos fuentes, la factura, la referencia
de pago y el importe. Exige al menos un documento de factura y un cruce sin
ambas identidades. Las lecturas repetidas del ERP sin documento no bastan.
Para verificar la separación, ejecutar los controles con la etiqueta
`invoice_integrity` en ambos destinos y `duplicate_monitor` en Neon.

## Criterios para autorizar un cambio posterior

| Prueba | Evidencia exigida |
|---|---|
| Lote de referencia de 15 facturas con 20 líneas | 15 extracciones distintas y 300 pares únicos. Verificar por factura ordinales 1 a 20, importes y moneda. Las 20 líneas son propias de este ejemplo. |
| Solo pruebas | 15 facturas y 300 líneas consultables para auditoría. Cero de esas filas en informes operativos. Cubierto por la prueba de integración de SQL Server. |
| Uso mixto y versiones | Una prueba posterior no desplaza la versión operativa. Dos corridas de la misma factura no duplican líneas. |
| Vínculos parciales, ambiguos o sin original | Conservar la evidencia y mantener el estado pendiente hasta resolver la entrada. No inferir identidad por importe o número aislado. |
| Fallo y reintento | Repetir por la misma corrida y versión sin duplicar resultados ni pedir nuevos votos. Confirmar solo después de verificar ambas escrituras. |
| Retirada de filas obsoletas | Una primera carga y su reintento idéntico funcionan sin permiso de borrado. Una reducción real requiere autorización y debe revertirse si falla. |

Antes de migrar, inventariar dependencias, comparar ambas lecturas en un entorno aislado y verificar la restauración de la versión anterior. Detener el cambio ante discrepancias de identidad, conteos, importes o clasificación. Registrar la aprobación y el plan de reversión en un PR separado. La validación sintáctica de DBML no ejecuta SQL ni comprueba por sí sola estos criterios.
