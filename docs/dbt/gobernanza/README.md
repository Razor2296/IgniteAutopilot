# Reconciliation data governance

**Review this guide before any migration.** The metadata describes the current system. Purple objects represent proposals that require approval. The diagrams are for review only.

| Question | Document |
|---|---|
| Where does each data item live today? | [01 · Current state](01_actual.dbml) |
| How could we link runs to extractions and separate tests? | [02 · Proposed design](02_propuesto.dbml) |
| Which operational columns and relationships exist? | [Operations and publication](../operacion.dbml) |
| How does the ERP record and reconcile an invoice? | [Business model](../negocio/conciliacion_pagos/00_caso_completo.dbml) |

Open each DBML separately in a local viewer. The governance diagrams show only the fields needed for decision review. Relationships across database engines and those involving views describe logical lineage. The ERP group stands apart because publication does not insert invoices into `ap`.

## Data ownership

| Data | System of record and key | How to use other representations |
|---|---|---|
| Original extraction | Ignite API · `ignite.extractions.id` | The JSON preserves the response from that execution. Search chunks support semantic retrieval. |
| Received file | Autopilot · `ignite_flow.documents.id` | `sha256` can hold a byte fingerprint or the synthetic value `ignite:<id>`. Preserve its provenance. |
| Operational extraction | Autopilot · `ignite_flow.extractions.document_id` | `rows` holds the normalized version. Keep it if the original is missing, corrections exist or the transformation cannot be reproduced. |
| Decision and match | Autopilot · `reconciliation_runs.id` and `reconciliation_matches.id` in `ignite_flow` | Preserve votes, reviews and supersession history. `mirror_version` identifies the version to publish. |
| Accounting invoice | ERP · `ap.facturas.factura_id` | Validate supplier and invoice number. Extracting a PDF does not create a journal entry or a payment. |
| Payment and bank transaction | ERP · `ap.pagos.pago_id` and `ap.movimientos_bancarios.movimiento_id` | Autopilot matching provides evidence. A test run leaves payments unchanged. |
| Published header and lines | Autopilot · `mirror.invoice_extractions` and `mirror.invoice_extraction_items` | Azure SQL receives one header per extraction and one line per `(extraction_id, item_number)` pair. Keep the JSON while consumers or audit requirements depend on it. |
| Reports | dbt · views in `rpt` and `rpt_conciliacion` | These views query the records above. dbt materializes seeds as tables. |

## Current dbt contract

The [data dictionary YAML files](../../../app/dbt_objects/README.md#erp-and-neon-data-dictionary) document `config.meta.governance` for five ERP sources, five Neon sources on the main path and three export views. The owner is the responsible system. Classification describes the scope of a dataset and grants no access.

| Field | Meaning |
|---|---|
| `owner` | System maintaining the data or projection. |
| `role` | Financial record, operational record, original extraction, normalized copy or export view. |
| `grain` | Columns identifying one row in the object. |
| `scope` | `operacion` for ERP, `mixto` for shared test and operational flows, `sin_clasificar` for extractions without their own flag. |

A view with `runtime_view` retains its runtime role. Python orchestrates the workflow and dbt executes it. The project and YAML determine physical names. Keep the existing SQL configuration blocks. Before standardizing defaults, review configuration readers and compare resolved names before and after the change. Preserve the special `reconciliation_request` materialization.

## Risks and proposed design

The Azure results view excludes tests and superseded matches. Invoice and line views require an explicit extraction ID in a current operational result before selecting the latest version per issuer and invoice. Audit tables also retain tests and unlinked extractions. A missing link alone cannot establish that an extraction belongs to a test.

### Historical recovery in Azure SQL

1. Back up view definitions and original JSON by run and version. Compare ordered Neon results (role `mirror_outcomes`) with Azure for the same completed, published, report-ready operational run. Check version, counts, order, number, outcome, score, amounts and supersession. Stop on any discrepancy.
2. In an explicit transaction, run [09_recover_invoice_links.sql](../../../app/dbt_objects/sql/conciliacion_pagos/09_recover_invoice_links.sql) for each run. Supply four parameters in order — UUID, version, original Azure JSON and verified Neon JSON. Fill only missing IDs in current results with a header in Azure. Preserve all other fields.
3. Apply the `mirror.latest_invoices` definition from [04_neon_mirror.sql](../../../app/dbt_objects/sql/conciliacion_pagos/04_neon_mirror.sql). Compare audit data, versions, columns, results and unique lines. Verify that every visible invoice has a current link. Rehearse with rollback before committing and repeat the checks from another connection.
4. Save the resulting state. Before reverting, confirm that versions, JSON and definitions still match that state. Restore only the changed definition and affected JSON in one transaction. If later publications exist, stop and review the differences.

### Invoice integrity checks

Run these commands from `app/dbt_objects` with the profiles for each environment. Each test queries one database.

```sh
dbt test --target erp --select tag:invoice_integrity
dbt test --target neon --select tag:invoice_integrity
dbt test --target azure_mirror --select tag:invoice_integrity
```

- The ERP check looks for leftover tables or views with the schema and alias of ephemeral project models. Use the target environment's profile and an identity with catalog visibility. The check drops nothing.
- Neon compares result links with the document and the superseding run. Azure checks identifiers in the JSON, headers and line sequence. A supersession must point to another run in the same scope.
- An alert groups differences in number, issuer, currency or total across lines by extraction. The comparison ignores outer whitespace, case and empty values. Formatting differences can still trigger an alert. Review sections 8 and 7 of the [Azure queries](../../../app/dbt_objects/sql/conciliacion_pagos/08_azure_mirror_consultas.sql) against the original document. Alerts preserve visibility and original data.
- When comparing engines, restrict checks to UUIDs published in Azure. Compare version, scope, counts, results by ordinal, decimal amounts and extraction/line pairs against their Neon JSON fields. Unpublished extractions need not exist in Azure.

### Follow-up work

1. Keep an auditable link from each invoice input to the run, version, ordinal and verified extraction. Preserve historical votes. If an ID is missing, verify the actual fingerprint and require an unambiguous match. Leave it pending if several issuers or versions are possible.
2. Publish the link alongside the projections. An extraction can belong to multiple runs. Test classification belongs to the run. Keep unlinked invoices out of operational reports until reviewed.
3. Select confirmed, current, unsuperseded operational links first. Then select the latest version by issuer and invoice. Check for the existence of a valid link to avoid multiplying lines. If an extraction appears in both a test and an operational run, show it once through the operational link.
4. Before reducing copies, demonstrate that fields, order, precision, currency, corrections and history can be reconstructed. For alternative extractions lacking an Ignite original, preserve local evidence and leave detail publication pending.
5. Agree with each owner on retention periods, consumers, permissions and exceptions. This phase authorizes no field removal, row transfers or permission expansion.

## Historical classification of E2E tests

The team applied the `clasificar_e2e_historico` dbt operation on December 26, 2026. It falls outside routine deployment. By default, the operation rolls back the transaction. Each target commits separately only with `--args '{apply: true}'`.

In Neon, four entire runs received the `es_prueba` flag. Two other runs retained their unrelated documents, and eight matches received `details.legacy_scope = synthetic_e2e`. The historical summary preserves original counters for mixed runs. The current summary uses operational matches. The export includes `is_test` for each synthetic result in mixed runs. Only one of these runs existed in Azure SQL. All five results remain available for audit, and one remains visible in operations.

The four full runs retain the original text in the `legacy_summary` JSON property. The one-time `normalizar_resumen_e2e` repair verified the fingerprints of the original texts and restored the approval function definition in the same transaction. The classification operation already includes this conversion for installations starting from the initial state.

The `legacy_source_pair` check compares both sources, the invoice, payment reference and amount. It requires at least one invoice document and a match lacking both identities. Repeated ERP reads without a document are insufficient. To verify separation, run the `invoice_integrity` checks on both targets and `duplicate_monitor` on Neon.

## Criteria for approving a future change

| Test | Required evidence |
|---|---|
| Reference batch of 15 invoices with 20 lines each | 15 distinct extractions and 300 unique pairs. Verify ordinals 1 through 20, amounts and currency for each invoice. The 20-line count applies only to this example. |
| Tests only | Auditors can query 15 invoices and 300 lines. Operational reports contain none of those rows. The SQL Server integration test covers this case. |
| Mixed use and versions | A later test cannot displace the operational version. Two runs for the same invoice produce no duplicate lines. |
| Partial or ambiguous links or missing originals | Preserve evidence and leave the input pending until resolved. Never infer identity from an amount or number alone. |
| Failure and retry | Retry the same run and version without duplicating results or requesting new votes. Confirm only after verifying both writes. |
| Removal of obsolete rows | An initial load and identical retry succeed without delete permission. A real reduction requires authorization and must roll back on failure. |

Before migrating, inventory dependencies, compare both reads in an isolated environment and verify restoration of the previous version. Stop on discrepancies in identity, counts, amounts or classification. Record approval and the rollback plan in a separate pull request. DBML syntax validation alone neither runs SQL nor verifies these criteria.
