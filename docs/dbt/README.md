# Modelo de datos dbt (DBML)

Objetos del proyecto dbt `ignite_dbt` (`app/dbt_objects`), caso de uso **conciliacion_pagos**, separados en dos vistas:

| Archivo | Qué muestra | Base | Esquemas |
|---|---|---|---|
| [`negocio.dbml`](negocio.dbml) | Los datos del negocio: proveedores, facturas, cuentas, movimientos bancarios y pagos del ERP, y los reportes de conciliación que dbt construye sobre ellos | SQL Server local `IgniteConciliacion` (target `erp`) | `ap` (fuentes), `rpt` (seeds, staging, intermediate, marts) |
| [`operacion.dbml`](operacion.dbml) | El registro operativo del flujo de pagos: lotes, correos, documentos, extracciones, fuentes, corridas y cruces, más el RAG de Ignite API, y sus reportes | Neon Postgres (target `neon`) | `ignite_flow` e `ignite` (fuentes), `rpt_conciliacion` (staging, marts) |

**Cómo verlos:** pega el archivo en https://dbdiagram.io (o usa una extensión DBML del editor). Los `TableGroup` agrupan
fuentes, staging, intermedios/seeds y reportes; las `Ref` son las llaves foráneas reales de las fuentes y los
`relationships` / llaves de los modelos. Las vistas de dbt no tienen llaves en la base: las llaves que se dibujan son las
que los tests de dbt verifican (`unique`, `not_null`, `unique_combination`, `relationships`).

**Cómo se mantienen:** son documentación, no código. Al agregar o cambiar un modelo, una columna o una fuente, actualiza el
`.dbml` correspondiente en el mismo PR. Para validarlos: `npx -p @dbml/cli dbml2sql docs/dbt/negocio.dbml --postgres`.

## Linaje de modelos

### Negocio (target `erp`)

```mermaid
flowchart LR
    subgraph ap["ap (ERP)"]
        prov[proveedores]
        cta[cuentas_bancarias]
        fac[facturas]
        mov[movimientos_bancarios]
        pag[pagos]
    end
    subgraph seeds["seeds"]
        crit[criterios_cruce]
        gasto[palabras_gasto_bancario]
    end
    subgraph stg["staging"]
        sprov[stg_erp__proveedores]
        scta[stg_erp__cuentas_bancarias]
        sfac[stg_erp__facturas]
        smov[stg_erp__movimientos]
        spag[stg_erp__pagos]
    end
    cruce[int_cruce_conciliacion]
    subgraph marts["marts (rpt)"]
        rcon[rpt_conciliacion]
        rres[rpt_resumen_conciliacion]
        rven[rpt_facturas_por_vencer]
        rant[rpt_antiguedad_saldos]
        rfpc[rpt_facturas_para_conciliar]
        rmpc[rpt_movimientos_para_conciliar]
    end
    usp[["ap.usp_conciliar(@aplicar)"]]
    autopilot(("Ignite Autopilot<br/>fuentes invoices / payments"))

    prov --> sprov
    cta --> scta
    fac --> sfac
    mov --> smov
    scta --> smov
    pag --> spag
    spag --> cruce
    sfac --> cruce
    sprov --> cruce
    smov --> cruce
    crit --> cruce
    sfac --> rcon
    sprov --> rcon
    smov --> rcon
    cruce --> rcon
    gasto --> rcon
    rcon --> rres
    rcon --> rven
    rcon --> rant
    sfac --> rfpc
    sprov --> rfpc
    smov --> rmpc
    cruce --> usp
    rfpc --> autopilot
    rmpc --> autopilot
```

### Operación (target `neon`)

```mermaid
flowchart LR
    subgraph flow["ignite_flow (Ignite Autopilot)"]
        b[batches]
        m[inbound_messages]
        d[documents]
        x[extractions]
        s[reconciliation_sources]
        r[reconciliation_runs]
        mt[reconciliation_matches]
    end
    ie["ignite.extractions<br/>(Ignite API)"]
    subgraph stg["staging"]
        sl[stg_flow__lotes]
        sm[stg_flow__mensajes]
        sd[stg_flow__documentos]
        sx[stg_flow__extracciones]
        sf[stg_flow__fuentes]
        sc[stg_flow__cruces]
        si[stg_ignite__extracciones]
    end
    subgraph marts["marts (rpt_conciliacion)"]
        rd[rpt_flow_documentos]
        rc[rpt_flow_cruce_erp]
        rl[rpt_flow_lotes]
    end
    chat(("Ignite Chat"))

    b --> sl
    m --> sm
    d --> sd
    x --> sx
    s --> sf
    mt --> sc
    r --> sc
    ie --> si
    sd --> rd
    sx --> rd
    sm --> rd
    sl --> rd
    si --> rd
    sc --> rc
    sd --> rc
    sf --> rc
    sl --> rl
    sd --> rl
    sm --> rl
    rl --> chat
    rc --> chat
```
