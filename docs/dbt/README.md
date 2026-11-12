# Modelo de datos dbt (DBML)

El proyecto dbt `ignite_dbt` (`app/dbt_objects`) tiene dos lados:

```mermaid
flowchart LR
    subgraph NEG["🏢 NEGOCIO · uno por caso"]
        direction TB
        C1["💳 conciliacion_pagos<br/>ERP → reportes"]:::caso
        C2["➕ próximo caso<br/>misma estructura"]:::futuro
    end
    subgraph OPE["⚙️ OPERACIÓN · compartida"]
        direction TB
        FL["📨 Flujo de documentos<br/>correo → extracción → conciliación<br/>(Neon ignite_flow)"]:::operacion
        RAG["🧠 RAG de Ignite API<br/>(Neon ignite)"]:::rag
    end
    FL -- "cada caso cruza<br/>lo que llega con su ERP" --> C1
    FL -.-> C2
    RAG --> FL

    classDef caso fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef futuro fill:#FAFAFA,stroke:#9E9E9E,stroke-dasharray:5 5,color:#616161
    classDef operacion fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef rag fill:#EFEBE9,stroke:#6D4C41,stroke-width:2px,color:#3E2723
    style NEG fill:#F5FAFF,stroke:#1E88E5
    style OPE fill:#F7F4FC,stroke:#5E35B1
```

| Lado | Dónde | Qué es |
|---|---|---|
| 🏢 **Negocio** | [`negocio/`](negocio/README.md) → una carpeta por caso, un archivo por capa | Los datos del cliente (su ERP) y los reportes de cada caso de negocio. Hoy: [`conciliacion_pagos`](negocio/conciliacion_pagos/README.md) |
| ⚙️ **Operación** | [`operacion.dbml`](operacion.dbml) | El registro del flujo de Ignite Autopilot en Neon: lotes, correos, documentos, extracciones, corridas y cruces, más el RAG de Ignite API. Es el mismo para todos los casos |

**Cómo verlos:** pega cualquier `.dbml` en https://dbdiagram.io (o usa una extensión DBML del editor). Los colores de los
encabezados y de los grupos indican la capa (ver [`negocio/README.md`](negocio/README.md)). Las vistas de dbt no tienen
llaves en la base: las que se dibujan son las que verifican los tests de dbt (`unique`, `not_null`, `unique_combination`,
`relationships`).

**Cómo se mantienen:** al agregar o cambiar un modelo, una columna o una fuente, actualiza el DBML en el mismo PR y valida:
`npx -p @dbml/cli dbml2sql <archivo>.dbml --postgres`. `core/test_repo_layout.py` falla si un objeto de dbt no está documentado.

## Linaje de la operación (target `neon`)

```mermaid
flowchart LR
    subgraph SRC["🗄️ Fuentes · ignite_flow (escribe Ignite Autopilot)"]
        b[batches]:::fuentes
        m[inbound_messages]:::fuentes
        d[documents]:::fuentes
        x[extractions]:::fuentes
        s[reconciliation_sources]:::fuentes
        r[reconciliation_runs]:::fuentes
        mt[reconciliation_matches]:::fuentes
    end
    ie["🧠 ignite.extractions<br/>(escribe Ignite API)"]:::rag
    subgraph STG["🧹 Staging · rpt_conciliacion.stg_*"]
        sl[stg_flow__lotes]:::staging
        sm[stg_flow__mensajes]:::staging
        sd[stg_flow__documentos]:::staging
        sx[stg_flow__extracciones]:::staging
        sf[stg_flow__fuentes]:::staging
        sc[stg_flow__cruces]:::staging
        si[stg_ignite__extracciones]:::staging
    end
    subgraph RPT["📊 Reportes · rpt_conciliacion.rpt_flow_*"]
        rd[rpt_flow_documentos]:::reportes
        rc[rpt_flow_cruce_erp]:::reportes
        rl[rpt_flow_lotes]:::reportes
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

    classDef fuentes fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef rag fill:#EFEBE9,stroke:#6D4C41,stroke-width:2px,color:#3E2723
    classDef staging fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef reportes fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef consumidor fill:#FFFDE7,stroke:#F9A825,stroke-width:2px,color:#5D4037
    style SRC fill:#F5FAFF,stroke:#1E88E5
    style STG fill:#F2FBFA,stroke:#00897B
    style RPT fill:#F4FBF4,stroke:#43A047
```
