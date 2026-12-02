# dbt_objects — Ignite business use cases as code

One dbt project (`ignite_dbt`), one folder per use case in `models/`, `macros/`, `seeds/`, `tests/` and `sql/`.
What every use case shares lives in `macros/comunes` (schema names, report language, the natural-key test).

| Use case | Folder | Status |
|---|---|---|
| Payment reconciliation | `conciliacion_pagos` | first use case |

A new use case is a sibling folder in each of those directories plus its block in `dbt_project.yml`.

```
dbt_project.yml · profiles.yml · run_dbt.ps1 · scripts/ (SQL Server infra)
macros/comunes/                  generate_schema_name, report_language (rpt_text / rpt_column), unique_combination
macros/<caso>/                   use-case macros (DDL, stored procedures)
models/<caso>/<target>/          staging → intermediate → marts, per database
seeds/<caso>/                    reference data
tests/<caso>/<target>/           singular tests
sql/<caso>/                      base scripts, examples and ready-to-run queries
```

## conciliacion_pagos — payment reconciliation

Two databases, each folder enabled only on its own target (one dbt run talks to one database):

| Target | Database | Models | Schema |
|---|---|---|---|
| `erp` | SQL Server local, `IgniteConciliacion` | `models/conciliacion_pagos/erp` | `rpt` |
| `neon` | Neon (`ignite-rag`), Autopilot's shared flow | `models/conciliacion_pagos/neon` | `rpt_conciliacion` |

- `sql/conciliacion_pagos/01_crear_base_y_datos.sql` — the ERP: 5 related tables in schema `ap` (proveedores, cuentas_bancarias, facturas, movimientos_bancarios, pagos), each with its primary key and natural key, and sample data covering every outcome. Run it again to reset the sample.
- `models/conciliacion_pagos/erp` — staging (`stg_erp__*`, one per table) → `int_cruce_conciliacion` (each invoice with the bank movement that pays it, one to one) → reports `rpt_conciliacion`, `rpt_resumen_conciliacion`, `rpt_facturas_por_vencer`, `rpt_antiguedad_saldos`, plus `rpt_facturas_para_conciliar` / `rpt_movimientos_para_conciliar`, the two sources Ignite Autopilot reads.
- `models/conciliacion_pagos/neon` — Autopilot's flow (`ignite_flow.*`) and Ignite API's RAG (`ignite.extractions`) → `rpt_flow_documentos`, `rpt_flow_cruce_erp` (latest reconciliation), `rpt_flow_lotes` (per batch).
- `macros/conciliacion_pagos/crear_llaves_erp.sql` — natural keys of the ERP tables, idempotent. `crear_procedimientos_erp.sql` — the stored procedures (upsert by natural key): `ap.usp_registrar_proveedor`, `usp_registrar_factura`, `usp_registrar_facturas_lote` (JSON), `usp_registrar_movimiento`, `usp_registrar_pago`, `usp_anular_factura`, `usp_conciliar`.
- `seeds/conciliacion_pagos/` — cross criteria and their score (English and Spanish), bank-charge words.
- `seeds/conciliacion_pagos/neon/` — synthetic E2E invoices and payments in the isolated Neon schema `autopilot_e2e`; `registrar_fuentes_e2e_neon` registers them in Autopilot's source catalog and the test asserts all three invoice/payment pairs.
- Tests: primary key (unique / not_null) on every model, natural keys (`unique_combination`), relationships and accepted values, plus `tests/conciliacion_pagos/erp` (reconciled invoices match the bank amount; the report covers every invoice and unused movement).
- `sql/conciliacion_pagos/02_ejemplo_nuevas_facturas.sql` — new invoices arrive (JSON batch, one with an invalid RUC), bank movements (one repeated), preview and apply the reconciliation; safe to run twice.
- `sql/conciliacion_pagos/03_consultas_reporte.sql` — ready-to-run queries straight to the report.
- `scripts/Upgrade-SqlEdition.ps1` — moves an expired SQL Server 2025 Evaluation (error 17051) to the free Enterprise Developer edition.

### Run it

```powershell
# once: dbt in its own venv (not in Autopilot's)
py -3.11 -m venv "$env:LOCALAPPDATA\IgniteAutopilot\dbt-venv"
& "$env:LOCALAPPDATA\IgniteAutopilot\dbt-venv\Scripts\pip" install "dbt-core>=1.12,<1.13" "dbt-sqlserver>=1.12,<1.13" "dbt-postgres>=1.11"

sqlcmd -S . -E -C -i sql\conciliacion_pagos\01_crear_base_y_datos.sql          # ERP tables + sample data
.\run_dbt.ps1 -Target erp -Command "run-operation crear_procedimientos_erp"    # keys + stored procedures
.\run_dbt.ps1                                                                 # dbt build on erp and neon
sqlcmd -S . -E -C -I -i sql\conciliacion_pagos\02_ejemplo_nuevas_facturas.sql  # new invoicing + reconciliation
.\run_dbt.ps1 -Language es                                                    # report values in Spanish (English by default)
.\run_dbt.ps1 -Command "docs generate"; .\run_dbt.ps1 -Target erp -Command "docs serve"   # lineage graph
```

For the isolated synthetic reconciliation records, follow [`docs/e2e-payment-flow.md`](../../docs/e2e-payment-flow.md); the E2E seed command uses target `neon` only and writes to `autopilot_e2e`.

SQL Server connects through shared memory (`lpc:localhost`, Windows authentication), so TCP/IP does not need to be enabled. Neon's connection is read from Key Vault `kvigniteautopilot` (`AUTOPILOT-DATABASE-URL`, signed-in Azure CLI) into the process environment only; no secret is stored in the project.

### Ignite Autopilot and Ignite Chat

Autopilot registers the two ERP report models as reconciliation sources:

- `sqlserver:IgniteConciliacion.rpt.rpt_facturas_para_conciliar` (role `invoices`): extracted invoices are confirmed against them.
- `sqlserver:IgniteConciliacion.rpt.rpt_movimientos_para_conciliar` (role `payments`): every invoice is matched with the movement that paid it.

What Autopilot concludes lands in Neon (`ignite_flow`); `models/conciliacion_pagos/neon` turns it into readable reports and Ignite Chat reads the latest run to talk about it.

### Duplicate quality control and Azure SQL publication

- Deploy the Neon views before updating the Azure publisher:
  `.\run_dbt.ps1 -Target neon -Command "run --select +rpt_flow_lotes_publicables"`.
- The publisher reads `rpt_conciliacion.rpt_flow_lotes_publicables`. A pending run with a finding in
  `rpt_flow_duplicados_confirmados` stays queued while compliant runs proceed. The audit view lists the affected run IDs.
- Schedule `.\run_dbt.ps1 -DuplicateAudit -EmailOnFailure` from a machine with the existing ERP and Neon credentials and
  Autopilot SMTP configured. dbt tests ERP business keys and confirmed Neon reconciliation identities. The command
  distinguishes duplicate findings from a failed audit, sends alerts to the configured owner and returns a nonzero exit
  code on failure. Use `-DuplicateAudit` alone for a check without email.
