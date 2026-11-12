# Negocio · modelos dbt por caso y por capa

Cada **caso de negocio** es una carpeta (igual que en `app/dbt_objects/models/<caso>`), y dentro, un archivo DBML por
**capa** más el modelo completo del caso. Todos los casos usan las mismas capas y los mismos colores, así un caso nuevo se
lee igual que el anterior.

## Casos

| Caso | Pregunta de negocio que responde | Base | Estado |
|---|---|---|---|
| [`conciliacion_pagos`](conciliacion_pagos/README.md) | ¿Qué facturas de proveedores ya se pagaron, cuáles faltan, cuáles vencieron y qué salió del banco sin factura? | SQL Server local `IgniteConciliacion` (target `erp`) | ✅ En uso |
| *(próximo caso)* | — | — | Agregar una carpeta con la misma estructura |

## Capas (iguales en todos los casos)

```mermaid
flowchart LR
    F["🗄️ 1 · Fuentes<br/>tablas del ERP + seeds"]:::fuentes
    S["🧹 2 · Staging<br/>stg_* limpias, una por tabla"]:::staging
    I["⚙️ 3 · Intermedio<br/>int_* lógica del caso"]:::intermedio
    R["📊 4 · Reportes<br/>rpt_* para personas y Autopilot"]:::reportes
    F --> S --> I --> R
    S --> R

    classDef fuentes fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef staging fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef intermedio fill:#FFF3E0,stroke:#FB8C00,stroke-width:2px,color:#E65100
    classDef reportes fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
```

| Capa | Archivo | Color | Qué contiene | Prefijo en dbt |
|---|---|---|---|---|
| 1 · Fuentes | `01_fuentes.dbml` | 🟦 `#1E88E5` (seeds 🟪 `#8E24AA`) | Tablas del sistema del cliente tal cual existen, y datos de referencia versionados | `source(...)`, `seeds/<caso>` |
| 2 · Staging | `02_staging.dbml` | 🟩 `#00897B` | Una vista por tabla fuente: columnas renombradas, textos normalizados, filas inválidas fuera | `stg_<sistema>__<tabla>` |
| 3 · Intermedio | `03_intermedio.dbml` | 🟧 `#FB8C00` | La lógica propia del caso (cruces, reglas, puntajes) | `int_<caso>` |
| 4 · Reportes | `04_reportes.dbml` | 🟢 `#43A047` | Lo que se consume: reportes, resúmenes y las fuentes que lee Ignite Autopilot | `rpt_<tema>` |
| Completo | `00_caso_completo.dbml` | todas | Todas las capas con todas sus relaciones, cada capa como grupo de color | — |

Cada archivo de capa se puede abrir solo en https://dbdiagram.io; las relaciones **entre** capas están en el completo y
en el linaje del README de cada caso.

## Agregar un caso nuevo

1. Crear `app/dbt_objects/models/<caso>/...` (y sus `seeds`, `macros`, `tests`, `sql`) como indica el skill `autopilot-core`.
2. Crear `docs/dbt/negocio/<caso>/` con `00_caso_completo.dbml`, `01_fuentes.dbml` … `04_reportes.dbml` y `README.md`
   (copiar los de `conciliacion_pagos` como plantilla y mantener los colores).
3. Agregar la fila del caso en la tabla de arriba.
4. Validar: `npx -p @dbml/cli dbml2sql docs/dbt/negocio/<caso>/00_caso_completo.dbml --postgres`.

El test `core/test_repo_layout.py` falla si un modelo, seed o fuente del caso no aparece en el modelo completo y en
exactamente una capa.
