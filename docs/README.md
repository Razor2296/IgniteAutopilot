# Documentación de Ignite Autopilot

| Documento | Contenido |
|---|---|
| [architecture.md](architecture.md) | Arquitectura del código en Mermaid: vista general, estructura de `app/`, ciclo de una tarea, flujo de pagos (horario y a pedido), capas de configuración y despliegue |
| [dbt/README.md](dbt/README.md) | Modelo de datos de dbt y linaje de modelos |
| [dbt/negocio.dbml](dbt/negocio.dbml) | DBML del lado **negocio**: ERP en SQL Server (`ap`) y reportes `rpt` |
| [dbt/operacion.dbml](dbt/operacion.dbml) | DBML del lado **operación**: flujo de pagos en Neon (`ignite_flow`, `ignite`) y reportes `rpt_conciliacion` |

Estos documentos acompañan al código; al cambiar la arquitectura o un modelo de dbt, actualízalos en el mismo PR.
