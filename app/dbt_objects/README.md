# dbt_objects — payment reconciliation as code

One dbt project, two databases:

| Target | Database | Models | Schema |
|---|---|---|---|
| `erp` | SQL Server local, `IgniteConciliacion` | `models/erp` | `rpt` |
| `neon` | Neon (`ignite-rag`), Autopilot's shared flow | `models/neon` | `rpt_conciliacion` |

Each folder builds only on its own target (one dbt run talks to one database).

## What's inside

- `sql/01_crear_base_y_datos.sql` — the ERP: 5 related tables in schema `ap` (proveedores, cuentas_bancarias, facturas, movimientos_bancarios, pagos) and sample data covering every outcome. Run it again to reset the sample.
- `models/erp` — staging (`stg_erp__*`, one per table) → `int_cruce_conciliacion` (each invoice with the bank movement that pays it, one to one) → reports `rpt_conciliacion`, `rpt_resumen_conciliacion`, `rpt_facturas_por_vencer`, `rpt_antiguedad_saldos`, plus `rpt_facturas_para_conciliar` / `rpt_movimientos_para_conciliar`, the two sources Ignite Autopilot reads.
- `models/neon` — Autopilot's flow (`ignite_flow.*`) and Ignite API's RAG (`ignite.extractions`) → `rpt_flow_documentos` (what arrived and what happened to it), `rpt_flow_cruce_erp` (latest reconciliation: extracted documents vs ERP and bank), `rpt_flow_lotes` (per batch, for Ignite Chat).
- `macros/crear_procedimientos_erp.sql` — the stored procedures that register new invoicing and apply the reconciliation (`ap.usp_registrar_proveedor`, `usp_registrar_factura`, `usp_registrar_facturas_lote` (JSON), `usp_registrar_movimiento`, `usp_registrar_pago`, `usp_anular_factura`, `usp_conciliar`).
- `seeds/criterios_cruce.csv` — the cross criteria and their score.
- Tests: unique / not_null / relationships / accepted_values on every source and model, plus `tests/erp` (reconciled invoices match the bank amount; the report covers every invoice and unused movement).
- `sql/02_ejemplo_nuevas_facturas.sql` — new invoices arrive (JSON batch, one with an invalid RUC), bank movements (one repeated), preview and apply the reconciliation.
- `sql/03_consultas_reporte.sql` — ready-to-run queries straight to the report.
- `scripts/Upgrade-SqlEdition.ps1` — moves an expired SQL Server 2025 Evaluation (error 17051) to the free Enterprise Developer edition.

## Run it

```powershell
# once: dbt in its own venv (not in Autopilot's)
py -3.11 -m venv "$env:LOCALAPPDATA\IgniteAutopilot\dbt-venv"
& "$env:LOCALAPPDATA\IgniteAutopilot\dbt-venv\Scripts\pip" install "dbt-core>=1.12,<1.13" "dbt-sqlserver>=1.12,<1.13" "dbt-postgres>=1.11"

sqlcmd -S . -E -C -i sql\01_crear_base_y_datos.sql          # ERP tables + sample data
.\run_dbt.ps1                                                # dbt build on erp and neon (seeds, models, tests)
.\run_dbt.ps1 -Target erp -Command "run-operation crear_procedimientos_erp"
sqlcmd -S . -E -C -I -i sql\02_ejemplo_nuevas_facturas.sql  # new invoicing + reconciliation
.\run_dbt.ps1 -Command "docs generate"; .\run_dbt.ps1 -Target erp -Command "docs serve"   # lineage graph
```

SQL Server connects through shared memory (`lpc:localhost`, Windows authentication), so TCP/IP does not need to be enabled. Neon's connection is read from Key Vault `kvigniteautopilot` (`AUTOPILOT-DATABASE-URL`, signed-in Azure CLI) into the process environment only; no secret is stored in the project.

## Ignite Autopilot

Autopilot registers the two ERP report models as reconciliation sources:

- `sqlserver:IgniteConciliacion.rpt.rpt_facturas_para_conciliar` (role `invoices`): extracted invoices are confirmed against them.
- `sqlserver:IgniteConciliacion.rpt.rpt_movimientos_para_conciliar` (role `payments`): every invoice is matched with the movement that paid it.

What Autopilot concludes lands in Neon (`ignite_flow`), and `models/neon` turns it into readable reports.
