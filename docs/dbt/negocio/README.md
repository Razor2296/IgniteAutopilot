# Business models by use case and layer

Each **business use case** has a folder matching `app/dbt_objects/models/<case>`. It contains a DBML file for each **layer** and a complete model. Every case uses the same layers and colors.

## Use cases

| Case | Business question | Database | Status |
|---|---|---|---|
| [`conciliacion_pagos`](conciliacion_pagos/README.md) | Which supplier invoices are paid, open or overdue? Which bank outflows have no invoice? | Local SQL Server `IgniteConciliacion` (target `erp`) | ✅ Active |
| *(next case)* | — | — | Add a folder with the same structure |

## Layers shared by all cases

```mermaid
flowchart LR
    F["🗄️ 1 · Sources<br/>ERP tables + seeds"]:::fuentes
    S["🧹 2 · Staging<br/>stg_* cleaned data, one per table"]:::staging
    I["⚙️ 3 · Intermediate<br/>int_* case logic"]:::intermedio
    R["📊 4 · Reports<br/>rpt_* for users and Autopilot"]:::reportes
    F --> S --> I --> R
    S --> R

    classDef fuentes fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef staging fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef intermedio fill:#FFF3E0,stroke:#FB8C00,stroke-width:2px,color:#E65100
    classDef reportes fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
```

| Layer | File | Color | Contents | dbt prefix |
|---|---|---|---|---|
| 1 · Sources | `01_fuentes.dbml` | 🟦 `#1E88E5` (seeds 🟪 `#8E24AA`) | Original customer tables and versioned reference data | `source(...)`, `seeds/<case>` |
| 2 · Staging | `02_staging.dbml` | 🟩 `#00897B` | One view per source table with renamed columns, normalized text and invalid rows removed | `stg_<system>__<table>` |
| 3 · Intermediate | `03_intermedio.dbml` | 🟧 `#FB8C00` | Case-specific matching, rules and scoring | `int_<case>` |
| 4 · Reports | `04_reportes.dbml` | 🟢 `#43A047` | Reports, summaries and the sources Ignite Autopilot reads | `rpt_<topic>` |
| Complete | `00_caso_completo.dbml` | All | Every layer and relationship, grouped by layer color | — |

Open individual layers in https://dbdiagram.io. The complete diagram and the lineage in each case README show relationships between layers.

## Adding a use case

1. Create `app/dbt_objects/models/<case>/...` and the corresponding `seeds`, `macros`, `tests` and `sql` folders following the `autopilot-core` skill.
2. Create `docs/dbt/negocio/<case>/00_caso_completo.dbml` and its `README.md`. Use `conciliacion_pagos` as a template with one color and one `TableGroup <case>__<layer>` per layer. **Every table needs at least one relationship.**
3. Generate the layer files with `python scripts/docs/generate_negocio_layers.py <case>`. Do not edit them manually. Each diagram shows all columns of its own tables and only the related columns of other layers in gray. This keeps every entity connected.
4. Add a row to the case table above.
5. Run `npx -p @dbml/cli dbml2sql docs/dbt/negocio/<case>/00_caso_completo.dbml --postgres`.

The checks in `core/test_repo_layout.py` require each model, seed and source to appear in the complete model and exactly one layer. They also reject isolated tables and layer files that differ from generator output.
