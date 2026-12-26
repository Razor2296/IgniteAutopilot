# Documentación de Ignite Autopilot

| Documento | Contenido |
|---|---|
| [architecture.md](architecture.md) | 🏗️ Arquitectura en Mermaid con colores: vista general, estructura de `app/`, una tarea, cuándo pide aprobación, flujo de pagos, ciclo de vida de un documento, configuración y despliegue |
| [dbt/README.md](dbt/README.md) | 📊 Modelo de datos de dbt: negocio vs. operación y linaje de la operación |
| [Gobernanza de dbt](dbt/gobernanza/README.md) | Responsables, copias entre Neon y Azure, diagramas actual y propuesto y criterios previos a una migración |
| [dbt/negocio/](dbt/negocio/README.md) | 🏢 **Negocio**, una carpeta por caso y un DBML por capa (fuentes, staging, intermedio, reportes). Hoy: [conciliación de pagos](dbt/negocio/conciliacion_pagos/README.md) |
| [dbt/operacion.dbml](dbt/operacion.dbml) | ⚙️ **Operación**, compartida por todos los casos: flujo de pagos en Neon (`ignite_flow`, `ignite`) y reportes `rpt_conciliacion` |

Estos documentos acompañan al código; al cambiar la arquitectura o un modelo de dbt, actualízalos en el mismo PR.
