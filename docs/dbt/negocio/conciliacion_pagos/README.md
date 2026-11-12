# Caso de negocio · Conciliación de pagos

**Qué resuelve:** cruza las facturas por pagar del ERP con los egresos del banco y dice, para cada factura, si ya se pagó,
si hay que revisarla, si está pendiente o vencida; y para cada egreso sin factura, si es un pago sin identificar o un
gasto bancario. Ignite Autopilot usa dos de estos reportes como fuentes para cruzar lo que llega por correo.

| Archivo | Capa |
|---|---|
| [`00_caso_completo.dbml`](00_caso_completo.dbml) | Todas las capas y relaciones |
| [`01_fuentes.dbml`](01_fuentes.dbml) | 🟦 ERP `ap.*` + 🟪 seeds |
| [`02_staging.dbml`](02_staging.dbml) | 🟩 `stg_erp__*` |
| [`03_intermedio.dbml`](03_intermedio.dbml) | 🟧 `int_cruce_conciliacion` |
| [`04_reportes.dbml`](04_reportes.dbml) | 🟢 `rpt_*` |

## Linaje por capas

```mermaid
flowchart LR
    subgraph L1["🗄️ 1 · Fuentes (ERP, esquema ap)"]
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
    subgraph L3["⚙️ 3 · Intermedio"]
        cruce[int_cruce_conciliacion]:::intermedio
    end
    subgraph L4["📊 4 · Reportes (rpt.rpt_*)"]
        rcon[rpt_conciliacion]:::reportes
        rres[rpt_resumen_conciliacion]:::reportes
        rven[rpt_facturas_por_vencer]:::reportes
        rant[rpt_antiguedad_saldos]:::reportes
        rfpc[rpt_facturas_para_conciliar]:::reportes
        rmpc[rpt_movimientos_para_conciliar]:::reportes
    end
    usp[["🛠️ ap.usp_conciliar(@aplicar)"]]:::consumidor
    autopilot(("🤖 Ignite Autopilot")):::consumidor
    personas(("👥 Personas<br/>Excel / SQL")):::consumidor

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

## Qué responde cada reporte

| Reporte | Pregunta | Quién lo usa |
|---|---|---|
| `rpt_conciliacion` | ¿Cómo está cada factura y cada egreso? (`resultado_codigo`: MATCHED, REVIEW_FUTURE_DATE, OVERDUE, PENDING, UNIDENTIFIED, BANK_CHARGE) | Personas, Excel |
| `rpt_resumen_conciliacion` | ¿Cuántas y por cuánto en cada resultado? | Gerencia |
| `rpt_facturas_por_vencer` | ¿Qué vence esta semana y qué ya venció? | Tesorería |
| `rpt_antiguedad_saldos` | ¿Cuánto debemos a cada proveedor, por antigüedad? | Finanzas |
| `rpt_facturas_para_conciliar` | ¿Qué dice el ERP que se debe? | Ignite Autopilot (fuente `invoices`) |
| `rpt_movimientos_para_conciliar` | ¿Qué salió del banco? | Ignite Autopilot (fuente `payments`) |

## Reglas que viven en el caso

- **Ventana de fechas:** `vars.ventana_dias_antes` (5) y `ventana_dias_despues` (60) en `dbt_project.yml`.
- **Criterios del cruce:** seed `criterios_cruce` (3 pago vinculado en el ERP · 2 monto + n° de factura · 1 monto + proveedor).
- **Gastos bancarios:** seed `palabras_gasto_bancario`.
- **Idioma de los textos:** `vars.report_language` (`en` por defecto, `es` a pedido); los filtros usan siempre `resultado_codigo`.
- **Aplicar en el ERP:** `ap.usp_conciliar(@aplicar = 1)` lee `int_cruce_conciliacion` y marca pagos, movimientos y facturas.
