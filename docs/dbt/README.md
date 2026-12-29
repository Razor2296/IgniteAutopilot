# dbt data model (DBML)

Before moving data, read the [governance guide](gobernanza/README.md). Compare the [current flow](gobernanza/01_actual.dbml) with the [proposed design](gobernanza/02_propuesto.dbml). Only the first diagram describes deployed objects.

The `ignite_dbt` project (`app/dbt_objects`) has two parts.

```mermaid
flowchart LR
    subgraph NEG["🏢 BUSINESS · one per use case"]
        direction TB
        C1["💳 conciliacion_pagos<br/>ERP → reports"]:::caso
        C2["➕ next case<br/>same structure"]:::futuro
    end
    subgraph OPE["⚙️ OPERATIONS · shared"]
        direction TB
        FL["📨 Document flow<br/>email → extraction → reconciliation<br/>(Neon ignite_flow)"]:::operacion
        RAG["🧠 Ignite API RAG<br/>(Neon ignite)"]:::rag
    end
    FL -- "each case matches incoming<br/>data against its ERP" --> C1
    FL -.-> C2
    RAG --> FL

    classDef caso fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef futuro fill:#FAFAFA,stroke:#9E9E9E,stroke-dasharray:5 5,color:#616161
    classDef operacion fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef rag fill:#EFEBE9,stroke:#6D4C41,stroke-width:2px,color:#3E2723
    style NEG fill:#F5FAFF,stroke:#1E88E5
    style OPE fill:#F7F4FC,stroke:#5E35B1
```

| Area | Location | Contents |
|---|---|---|
| 🏢 **Business** | [`negocio/`](negocio/README.md) has one folder per case and one file per layer | Customer ERP data and case reports. The current case is [`conciliacion_pagos`](negocio/conciliacion_pagos/README.md). |
| ⚙️ **Operations** | [`operacion.dbml`](operacion.dbml) | The shared Ignite Autopilot record in Neon covers batches, messages, documents, extractions, runs, matches and Ignite API RAG data. |

**Viewing diagrams.** Paste a `.dbml` file into https://dbdiagram.io or open it with a DBML editor extension. Header and group colors identify the [layer](negocio/README.md). The keys drawn for dbt views represent constraints checked by dbt tests (`unique`, `not_null`, `unique_combination` and `relationships`). The database does not enforce these keys on views.

**Maintenance.** When adding or changing a model, column or source, update the DBML in the same pull request. Validate it with `npx -p @dbml/cli dbml2sql <file>.dbml --postgres`. The tests in `core/test_repo_layout.py` flag undocumented dbt objects.

## Processing statistics and file metadata

| Object | Contents |
|---|---|
| `ignite_flow.processing_stats` | One row per document call to Ignite API or Gemini. Records the step (classify, extract, complete, etc.), service, provider, model, input/output/total tokens, elapsed time measured by Autopilot, service-reported duration, result and error. |
| `ignite_flow.documents` (file columns) | Unique intake key, extension, category, size in MB, receipt count and last receipt. An adopted extraction uses `ignite:<id>` and can coexist with a SHA-256 record for the same bytes. |
| `rpt_flow_estadisticas` | Calls, errors, documents, tokens and duration (average, p95, maximum and total) by day, service, provider, model and step. |
| `rpt_flow_archivos` | File metadata, duplicates avoided and processing cost in calls, tokens and time. |

## Operational lineage (target `neon`)

```mermaid
flowchart LR
    subgraph SRC["🗄️ Sources · ignite_flow (written by Ignite Autopilot)"]
        b[batches]:::fuentes
        m[inbound_messages]:::fuentes
        d[documents]:::fuentes
        x[extractions]:::fuentes
        s[reconciliation_sources]:::fuentes
        r[reconciliation_runs]:::fuentes
        mt[reconciliation_matches]:::fuentes
        ps["📈 processing_stats<br/>tokens · duration"]:::estadistica
    end
    ie["🧠 ignite.extractions<br/>(written by Ignite API)"]:::rag
    subgraph STG["🧹 Staging · rpt_conciliacion.stg_*"]
        sl[stg_flow__lotes]:::staging
        sm[stg_flow__mensajes]:::staging
        sd[stg_flow__documentos]:::staging
        sx[stg_flow__extracciones]:::staging
        sf[stg_flow__fuentes]:::staging
        sc[stg_flow__cruces]:::staging
        si[stg_ignite__extracciones]:::staging
        se[stg_flow__estadisticas]:::staging
    end
    subgraph RPT["📊 Reports · rpt_conciliacion.rpt_flow_*"]
        rd[rpt_flow_documentos]:::reportes
        rc[rpt_flow_cruce_erp]:::reportes
        rl[rpt_flow_lotes]:::reportes
        re["📈 rpt_flow_estadisticas<br/>by day · service · model"]:::estadistica
        ra["🗂️ rpt_flow_archivos<br/>metadata · duplicates · cost"]:::estadistica
    end
    chat(("💬 Ignite Chat")):::consumidor

    b --> sl
    m --> sm
    d --> sd
    x --> sx
    s --> sf
    mt & r --> sc
    ie --> si
    sd & sx & sm & sl & si --> rd
    sc & sd & sf --> rc
    sl & sd & sm --> rl
    rl & rc --> chat
    ps --> se
    se --> re
    se & sd --> ra

    classDef fuentes fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef estadistica fill:#FCE4EC,stroke:#D81B60,stroke-width:2px,color:#880E4F
    classDef rag fill:#EFEBE9,stroke:#6D4C41,stroke-width:2px,color:#3E2723
    classDef staging fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef reportes fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef consumidor fill:#FFFDE7,stroke:#F9A825,stroke-width:2px,color:#5D4037
    style SRC fill:#F5FAFF,stroke:#1E88E5
    style STG fill:#F2FBFA,stroke:#00897B
    style RPT fill:#F4FBF4,stroke:#43A047
```
