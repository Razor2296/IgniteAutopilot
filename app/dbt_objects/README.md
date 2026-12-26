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
models/<caso>/<target>/          business/ and metadata/ inputs → intermediate/ → marts/
seeds/<caso>/                    reference data
tests/<caso>/<target>/           singular tests
sql/<caso>/                      base scripts, examples and ready-to-run queries
```

## conciliacion_pagos — payment reconciliation

Each target groups inputs by purpose. The existing `intermediate/` and `marts/` paths stay stable for consumers that read SQL files directly. Use tags to select by purpose across all layers.

| Target | `business/` | `metadata/` |
|---|---|---|
| ERP | Staging for suppliers, accounts, invoices, movements and payments | Properties and tests for matching criteria and bank-charge keywords. The CSVs remain in `seeds/`. |
| Neon | Staging for documents, extractions and reconciliation outcomes | Staging for batches, messages, source configuration and processing statistics |

Business models answer financial questions, including approval and duplicate checks. Metadata models track provenance, quality, processing and publication. The tags describe the primary purpose of each object. Dependencies can cross these groups within a target.

From `app/dbt_objects`, inspect the groups without building database objects:

```powershell
dbt ls --profiles-dir . --target erp --select tag:business --resource-type model
dbt ls --profiles-dir . --target erp --select tag:metadata --resource-type seed
dbt ls --profiles-dir . --target neon --select tag:metadata --resource-type model
```

Use `+tag:business` to include upstream dependencies. The request-only model still requires a reconciliation request ID. Folder-based selectors for the old staging paths should use `path:models/conciliacion_pagos/*/*/staging/*` or select models by name.

### Neon runtime views

The six views used by invoice corrections and Azure publication declare a stable
`config.meta.runtime_view` role in `models/conciliacion_pagos/neon/schema.yml`.
Python resolves each role from its model name and the target's `+schema` in
`dbt_project.yml`. Set a literal `config.alias` or `config.schema` on that model
to override the defaults. Use lowercase PostgreSQL identifiers and preserve the
output columns. The runtime reads bundled YAML without evaluating Jinja or
model-local SQL config. Deploy the views and restart the application with the
matching dbt files when changing a binding.

The [flow store](sql/conciliacion_pagos/runtime/flow_store.sql) and
[publication](sql/conciliacion_pagos/runtime/reconciliation_mirror.sql) catalogs
hold named SQL statements for psycopg. Each statement starts with `-- name: key`.
Use `{{ runtime_view(role) }}` for model-backed views and bind values with psycopg
placeholders. The application resolves these markers at runtime. The bootstrap
view `v_batch_summary` is defined in `ignite_flow_schema.sql` and read by the
`batch_summaries` statement. These SQL resources ship with the app and run on
its existing connection, outside a normal dbt build.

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
- `seeds/conciliacion_pagos/neon/` contains four synthetic pairs in `autopilot_e2e`. Three match exactly. FAC-2026-004 exercises review with a PEN 500 invoice and PEN 480 payment. The registration macro keeps the sources disabled.
- Tests: primary key (unique / not_null) on every model, natural keys (`unique_combination`), relationships and accepted values, plus `tests/conciliacion_pagos/erp` (reconciled invoices match the bank amount; the report covers every invoice and unused movement).
- `sql/conciliacion_pagos/02_ejemplo_nuevas_facturas.sql` — new invoices arrive (JSON batch, one with an invalid RUC), bank movements (one repeated), preview and apply the reconciliation; safe to run twice.
- `sql/conciliacion_pagos/03_consultas_reporte.sql` — ready-to-run queries straight to the report.
- `scripts/Upgrade-SqlEdition.ps1` — moves an expired SQL Server 2025 Evaluation (error 17051) to the free Enterprise Developer edition.

### Run it

The Windows installer runs `packaging/Install-DbtVenv.ps1` and creates this environment only when `dbt.exe` is missing.
A source checkout can create the same folder by hand:

```powershell
# once, when the installer has not already created it: dbt in its own venv (not in Autopilot's)
py -3.11 -m venv "$env:LOCALAPPDATA\IgniteAutopilot\dbt-venv"
& "$env:LOCALAPPDATA\IgniteAutopilot\dbt-venv\Scripts\python" -m pip install "dbt-core>=1.12,<1.13" "dbt-sqlserver>=1.12,<1.13" "dbt-postgres>=1.11,<1.12" "pyodbc>=5.1" "sqlparse>=0.6,<0.7" "setuptools>=84.1" "pip>=26.2"

sqlcmd -S . -E -C -i sql\conciliacion_pagos\01_crear_base_y_datos.sql          # ERP tables + sample data
.\run_dbt.ps1 -Target erp -Command "run-operation crear_procedimientos_erp"    # keys + stored procedures
.\run_dbt.ps1                                                                 # dbt build on erp and neon
sqlcmd -S . -E -C -I -i sql\conciliacion_pagos\02_ejemplo_nuevas_facturas.sql  # new invoicing + reconciliation
.\run_dbt.ps1 -Language es                                                    # report values in Spanish (English by default)
.\run_dbt.ps1 -Command "docs generate"; .\run_dbt.ps1 -Target erp -Command "docs serve"   # lineage graph
```

### Publicación de reglas y vistas de Neon

Al integrar en `main`, el flujo de ACA calcula qué publicar mediante
`scripts/ci/neon_release.py`. Un cambio exclusivo del SQL de vistas de Neon
o de la macro de reglas omite la imagen MCP. Los cambios mixtos publican
primero las vistas y las reglas, luego despliegan la aplicación. El flujo
usa la identidad de Azure para leer `AUTOPILOT-DATABASE-URL` de Key Vault.
La opción manual `neon_only` vuelve a publicar desde la revisión vigente
de `main`. Una reversión de imagen no modifica las reglas. Para revertir
el SQL, revierte su cambio en Git e integra la corrección en `main`.

El despliegue prueba las vistas, ejecuta los modelos de vista de Neon y
publica las funciones mediante el siguiente comando desde esta carpeta.
Las vistas se actualizan por separado. La publicación de funciones,
el trigger y sus comprobaciones comparten una transacción.

```sh
dbt run --profiles-dir . --target neon --select config.materialized:reconciliation_request --vars 'publish_reconciliation_rules: true'
```

Los nombres físicos del esquema, funciones, trigger y restricción se definen
en `vars.reconciliation_objects` de `dbt_project.yml`. La tabla temporal se
resuelve desde `sources.yml`. El MCP consulta la función del rol `dispatch` con parámetros vinculados para
`invoice_amounts`, `validate` y `match`. Cada consulta comprueba el mapa de
campos y los criterios que se muestran en Excel. Si difieren, actualiza
el cliente. La conciliación manual hace esta comprobación antes de extraer
archivos. El servidor no recurre a una copia local del cálculo.

Los clientes anteriores todavía ejecutan su CLI. El trigger resuelve la
solicitud al insertar en `ignite_flow.reconciliation_requests`, antes del
UPDATE condicionado a un resultado nulo. El contrato inicial se conserva
mediante la función del rol `baseline`. Si el contrato cambia, esos clientes
deben actualizarse. Este mecanismo presupone el formato de solicitudes
vigente durante la migración. No repara instalaciones con archivos duplicados.
Las vistas del ERP local y la publicación del espejo de Azure SQL conservan
sus procesos propios. El proyecto instalado aún aporta metadatos, consultas
de ejecución y la configuración de campos que interpreta Python.

Business defaults are defined in `dbt_project.yml`.
The `invoice_extraction_fields` mapping in that file assigns template properties to
reconciliation roles. Add an alias there when an Ignite API field is renamed. Extra
properties stay in the original extracted rows and do not become matching inputs automatically.

### Reprocess one invoice

Preserve the existing `document_id`. When the extraction changes, the MCP updates its existing extraction row
in place (SCD Type 1), then invokes dbt for that invoice. The extraction writer replaces embedded NUL characters
with spaces before persisting text and JSONB in PostgreSQL. dbt computes the new outcome. The audit transaction
writes the new run and marks prior results for that invoice as superseded. Both outcomes remain queryable.

The local E2E used five original PDFs and the five original movements from the PEN test fixture. The initial
batch and each manual reprocess matched at 100 points. The audit confirmed five stable document IDs, five
superseded outcomes and five current outcomes. This verifies the local flow. The
[deployment and migration sequence](../../docs/e2e-payment-flow.md#reconcile-one-existing-invoice) applies to shared environments.


To run the Python reconciliation regressions locally, set `RECONCILIATION_TEST_DSN` to a
disposable PostgreSQL database named `autopilot_test` on `127.0.0.1` and run
`python -m pytest app/tests/unit/mcp_servers`. The SQL fixture runs the production model in a transaction and rolls it back. Put dbt with the PostgreSQL
adapter on PATH to include the real CLI integration test.

For the isolated synthetic reconciliation records, follow [`docs/e2e-payment-flow.md`](../../docs/e2e-payment-flow.md); the E2E seed command uses target `neon` only and writes to `autopilot_e2e`.

SQL Server connects through shared memory (`lpc:localhost`, Windows authentication), so TCP/IP does not need to be enabled. Neon's connection is read from Key Vault `kvigniteautopilot` (`AUTOPILOT-DATABASE-URL`, signed-in Azure CLI) into the process environment only; no secret is stored in the project.

### Ignite Autopilot and Ignite Chat

Autopilot registers the two ERP report models as reconciliation sources:

- `sqlserver:IgniteConciliacion.rpt.rpt_facturas_para_conciliar` (role `invoices`): extracted invoices are confirmed against them.
- `sqlserver:IgniteConciliacion.rpt.rpt_movimientos_para_conciliar` (role `payments`): every invoice is matched with the movement that paid it.

What Autopilot concludes lands in Neon (`ignite_flow`); `models/conciliacion_pagos/neon` turns it into readable reports and Ignite Chat reads the latest run to talk about it.

### Invoice identity and counters

Automatic linking requires one candidate in both directions by size, extension,
template and time. Ambiguous candidates remain unlinked and are excluded from
external adoption. Supply the verified Ignite extraction ID for manual review.
Corrections compare the invoice number and issuer. When either side has a usable
RFC_Emisor, both sides need the same single ID. Otherwise both normalized supplier
names must agree. A stale row revision requires a fresh review.

### Diccionario de datos de ERP y Neon

Los archivos YAML de dbt contienen el diccionario en español. Cada entidad
describe qué representa una fila. Cada columna incluye su nombre técnico,
tipo de dato y significado. Las pruebas de datos documentan las restricciones
de unicidad, valores permitidos y relaciones cuando corresponden.

| Entidad | ERP | Neon |
|---|---|---|
| Tablas de origen | [sources.yml](models/conciliacion_pagos/erp/sources.yml) | [sources.yml](models/conciliacion_pagos/neon/sources.yml) |
| Vistas | [schema.yml](models/conciliacion_pagos/erp/schema.yml) | [schema.yml](models/conciliacion_pagos/neon/schema.yml) |
| Datos de referencia y pruebas | [seed_properties.yml](models/conciliacion_pagos/erp/metadata/seed_properties.yml) | [schema.yml](seeds/conciliacion_pagos/neon/schema.yml) |

Cada modelo SQL declara su materialización y su alias en `config()`. Las vistas
conservan el nombre del modelo. Si se cambia un alias, hay que actualizar
también `config.alias` en el YAML para que Autopilot resuelva el mismo nombre.
La operación de conciliación mantiene la materialización `reconciliation_request`.

En cada columna, `config.meta.primary_key` identifica una clave o una parte
de una clave compuesta. En `rpt_conciliacion`, `conditional_key` distingue
las dos claves opcionales. Una factura sin pago no tiene `movimiento_id`
y un egreso sin factura no tiene `factura_id`.

Las columnas con `foreign_key` indican la entidad de destino mediante
`referenced_model` (modelo o semilla) o `referenced_source` (fuente y tabla),
además de `referenced_column`. La prueba `relationships` comprueba los valores
no nulos. En las vistas estas claves son lógicas y no crean restricciones
físicas. Las dependencias de lectura de cada vista se declaran con `ref()`
y `source()` en el SQL.

Para consultar el catálogo de un destino desde esta carpeta, ejecuta
`dbt docs generate --profiles-dir . --target erp` y luego
`dbt docs serve --profiles-dir . --target erp`. Para Neon, configura la
conexión y sustituye `erp` por `neon` en ambos comandos.
El modelo `int_ejecutar_conciliacion` publica funciones y no expone
columnas propias. Las solicitudes de clientes anteriores se describen en
`ignite_flow.reconciliation_requests`.

### Unit tests for ERP and Neon views

Every reporting, staging and intermediate view has a native dbt unit test.
Keep synthetic SQL inputs and expected rows in one `unit_tests.yml` per target,
grouped by layer and purpose. SQL fixtures supply their own column types, so the tests can run before
any source tables or parent views exist. The request materialization is covered
by the CLI integration test separately.

Tag SQLite-compatible unit cases with `sqlite` for offline replay. Keep
multi-model test SQL in `tests/conciliacion_pagos/neon/fixtures/*.sql.jinja`.
These templates run only in pytest. Use `ref()` and `source()` for relations
and `install()` to render a real model as a test view. The Python scenarios
select a fixture and bind values. The test catalog resolves schemas, aliases
and source identifiers from dbt settings.

Run `python -m pytest app/tests/unit/dbt_objects` from the repository root for
the coverage check and offline regression tests. To run the SQL on its native
engine, use an isolated test profile from this directory. The ERP profile
needs a writable SQL Server test database with the `rpt` schema. The Neon
profile should point to a disposable PostgreSQL database. The dbt CLI uses
its own profile settings independently of `RECONCILIATION_TEST_DSN`.

```powershell
dbt test --profiles-dir $testProfiles --target erp --select test_type:unit
dbt test --profiles-dir $testProfiles --target neon --select test_type:unit
```

CI runs these checks on SQL Server LocalDB and PostgreSQL. The separate
data tests require populated relations.

### Historical and current reconciliation

Only completed, report-ready operational runs participate in current invoice ranking.
Use `rpt_flow_resumen_historico` for original per-run counters and
`rpt_flow_resumen_vigente` for counts by current business state. Replaced
outcomes remain in history. Neither report includes practice runs.

### Duplicate quality control and Azure SQL publication

To refresh the Azure invoice extraction mirror, build the Neon export model and invoke
the publisher with the configured Neon and Azure SQL connections. Autopilot transfers the
snapshot to the dbt `azure_mirror` target over stdin. The dbt operation
`publish_azure_reconciliation_mirror` owns the SQL writes and verification, using the
desktop Entra identity or the hosted managed identity.

```powershell
# From the repository root
& ./app/dbt_objects/run_dbt.ps1 -Target neon -Command "build --select +rpt_azure_invoice_extraction_items +rpt_flow_lotes_publicables int_flow_publication_dependencies +rpt_flow_resumen_vigente"
$env:PYTHONPATH = (Resolve-Path ./app).Path
$runId = [guid](Read-Host "Approved run UUID")
& "$env:LOCALAPPDATA/IgniteAutopilot/venv/Scripts/python.exe" -m dbt_objects.scripts.publish_neon_mirrors --run-id $runId
```

The export includes the complete extraction JSON and processing metadata. Azure
exposes the metadata as typed computed columns and the full extracted document
as `extracted_info`, derived from the stored payload on every read.
`mirror.invoice_extraction_items` stores one record per supported source
row, keyed by extraction ID and source item number. It exposes the template
fields as columns and keeps their original text representations.
`mirror.latest_invoices` keeps the current extraction of each supplier invoice,
and `mirror.latest_invoice_items` lists that invoice's own line items. Apply
`sql/conciliacion_pagos/04_neon_mirror.sql` to create those views, then query
them with `sql/conciliacion_pagos/08_azure_mirror_consultas.sql`. The
publisher upserts by extraction ID, verifies the Azure snapshot before committing,
and publishes eligible pending operational reconciliation runs through the existing
publisher. Test runs continue to use the explicit test publication workflow.
With the Azure SQL mirror configured, completed file, test, scheduled and single-invoice
correction runs queue their results after the workbook is ready. Publication refreshes
the extraction tables and verifies the run version before acknowledging it in Neon.
Deploy the Neon views before restarting clients with the updated SQL catalogs.
The publisher includes pending ancestors of the requested correction, never an
unrelated batch. It commits their snapshots together in Azure SQL and acknowledges
all versions together in Neon. Retry the requested ID after a failed commit or
acknowledgment. For older corrections already acknowledged, retry each outstanding
historical ID explicitly. Invoice refresh and run publication remain separate transactions.

Invoice_Standard, Factura and Invoice_Custom use the standard field names.
`mirror.invoice_projection_status` identifies unsupported templates and incomplete
payloads. Their raw records remain available. Only a complete item snapshot or an
explicit empty array/object retires lines for that extraction. Apply the updated
Azure views after the invoice tables exist. Previously published data requires a
fresh snapshot to acquire the new status and item count.

The integration tests in `app/tests/unit/mcp_servers/test_reconciliation_integrity.py`
use the disposable local `autopilot_test` database selected by `RECONCILIATION_TEST_DSN`.
Set `AUTOPILOT_TEST_LOCAL_SQLSERVER=1` to also exercise the Azure macros against a
unique schema in localhost's SQL Server tempdb using ODBC Driver 18 and Windows
authentication. The test rolls back the outer transaction and verifies cleanup.

- Deploy the Neon views before updating the Azure publisher:
  `.\run_dbt.ps1 -Target neon -Command "run --select +rpt_flow_lotes_publicables int_flow_publication_dependencies +rpt_azure_invoice_extraction_items"`.
- The publisher reads `rpt_conciliacion.rpt_flow_lotes_publicables`. A pending run with a finding in
  `rpt_flow_duplicados_confirmados` stays queued while compliant runs proceed. The audit view lists the affected run IDs.
- Schedule `.\run_dbt.ps1 -DuplicateAudit -EmailOnFailure` from a machine with the existing ERP and Neon credentials and
  Autopilot SMTP configured. dbt tests ERP business keys and confirmed Neon reconciliation identities. The command
  distinguishes duplicate findings from a failed audit, sends alerts to the configured owner and returns a nonzero exit
  code on failure. Use `-DuplicateAudit` alone for a check without email.
