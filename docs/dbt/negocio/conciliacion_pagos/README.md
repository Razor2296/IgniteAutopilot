# Business use case · Payment reconciliation

This case matches ERP payables against bank outflows. Each invoice is paid, needs review, is pending or is overdue. Each outflow without an invoice is either an unidentified payment or a bank charge. Ignite Autopilot uses two reports to match incoming email documents.

| File | Layer |
|---|---|
| [`00_caso_completo.dbml`](00_caso_completo.dbml) | All layers and relationships |
| [`01_fuentes.dbml`](01_fuentes.dbml) | 🟦 ERP `ap.*` + 🟪 seeds |
| [`02_staging.dbml`](02_staging.dbml) | 🟩 `stg_erp__*` |
| [`03_intermedio.dbml`](03_intermedio.dbml) | 🟧 `int_cruce_conciliacion` |
| [`04_reportes.dbml`](04_reportes.dbml) | 🟢 `rpt_*` |

## Lineage by layer

```mermaid
flowchart LR
    subgraph L1["🗄️ 1 · Sources (ERP, ap schema)"]
        prov[proveedores]:::fuentes
        cta[cuentas_bancarias]:::fuentes
        fac[facturas]:::fuentes
        mov[movimientos_bancarios]:::fuentes
        pag[pagos]:::fuentes
        crit[criterios_cruce]:::seed
        gasto[palabras_gasto_bancario]:::seed
    end
    subgraph L2["🧹 2 · Staging (rpt.stg_erp__*)"]
        sprov[stg_erp__proveedores]:::staging
        scta[stg_erp__cuentas_bancarias]:::staging
        sfac[stg_erp__facturas]:::staging
        smov[stg_erp__movimientos]:::staging
        spag[stg_erp__pagos]:::staging
    end
    subgraph L3["⚙️ 3 · Intermediate"]
        cruce[int_cruce_conciliacion]:::intermedio
    end
    subgraph L4["📊 4 · Reports (rpt.rpt_*)"]
        rcon[rpt_conciliacion]:::reportes
        rres[rpt_resumen_conciliacion]:::reportes
        rven[rpt_facturas_por_vencer]:::reportes
        rant[rpt_antiguedad_saldos]:::reportes
        rfpc[rpt_facturas_para_conciliar]:::reportes
        rmpc[rpt_movimientos_para_conciliar]:::reportes
    end
    usp[["🛠️ ap.usp_conciliar(@aplicar)"]]:::consumidor
    autopilot(("🤖 Ignite Autopilot")):::consumidor
    personas(("👥 Users<br/>Excel / SQL")):::consumidor

    prov --> sprov
    cta --> scta
    fac --> sfac
    mov --> smov
    scta --> smov
    pag --> spag
    sfac & sprov & smov & spag & crit --> cruce
    sfac & sprov & smov & cruce & gasto --> rcon
    rcon --> rres & rven & rant
    sfac & sprov --> rfpc
    smov --> rmpc
    cruce --> usp
    rfpc & rmpc --> autopilot
    rcon & rres & rven & rant --> personas

    classDef fuentes fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef seed fill:#F3E5F5,stroke:#8E24AA,stroke-width:2px,color:#4A148C
    classDef staging fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef intermedio fill:#FFF3E0,stroke:#FB8C00,stroke-width:2px,color:#E65100
    classDef reportes fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef consumidor fill:#FFFDE7,stroke:#F9A825,stroke-width:2px,color:#5D4037
    style L1 fill:#F5FAFF,stroke:#1E88E5
    style L2 fill:#F2FBFA,stroke:#00897B
    style L3 fill:#FFFAF2,stroke:#FB8C00
    style L4 fill:#F4FBF4,stroke:#43A047
```

## Report guide

| Report | Question | Audience |
|---|---|---|
| `rpt_conciliacion` | What is the status of each invoice and outflow? (`resultado_codigo` values include MATCHED, REVIEW_FUTURE_DATE, OVERDUE, PENDING, UNIDENTIFIED and BANK_CHARGE.) | Users, Excel |
| `rpt_resumen_conciliacion` | What are the count and total amount for each outcome? | Management |
| `rpt_facturas_por_vencer` | What is due this week or already overdue? | Treasury |
| `rpt_antiguedad_saldos` | How much do we owe each supplier by age of debt? | Finance |
| `rpt_facturas_para_conciliar` | What does the ERP show as payable? | Ignite Autopilot (`invoices` source) |
| `rpt_movimientos_para_conciliar` | Which funds left the bank account? | Ignite Autopilot (`payments` source) |

## Case rules

- **Date window.** See `vars.ventana_dias_antes` (5) and `ventana_dias_despues` (60) in `dbt_project.yml`.
- **Match criteria.** The `criterios_cruce` seed assigns 3 to a linked ERP payment, 2 to an amount and invoice number match, and 1 to an amount and supplier match.
- **Bank charges.** See the `palabras_gasto_bancario` seed.
- **Report language.** `vars.report_language` defaults to `en` and accepts `es` on request. Filters always use `resultado_codigo`.
- **Apply to ERP.** `ap.usp_conciliar(@aplicar = 1)` reads `int_cruce_conciliacion` and marks payments, transactions and invoices.
