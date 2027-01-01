# Payment flow E2E POC

This runbook exercises synthetic invoice/payment documents from Gmail through Blob Storage, Event Grid, the Azure
Function, Ignite API and Neon, then verifies both a deterministic match and a Foundry advisory for human review on the
Autopilot desktop. It does not send messages or deploy resources; an operator performs those actions after checking
the target mailbox and subscription.

## Reconcile one existing invoice

Use this sequence for a single-invoice operational run. The Gmail procedure below is for synthetic batches.

1. Deploy the reviewed Autopilot release to Azure Container Apps, Cloud Run and each desktop that writes to the
   shared flow. Verify the active traffic revisions and image commit tags, and verify each desktop release.
   A successful health check alone does not identify the running commit. The Windows installer creates the
   per-user dbt virtual environment when `dbt.exe` is missing and keeps one that already exists. Reconciliation
   also accepts `dbt` on PATH. The cloud image includes the CLI.
2. Verify that the additive Neon and Azure SQL schema changes and Neon reporting views are present. Keep the legacy
   settlement indexes until every writer supports superseded results. Then apply
   [the compatibility migration](../../../app/dbt_objects/sql/conciliacion_pagos/05_enable_invoice_corrections.sql).
3. Resolve the exact invoice number with `documents__lookup_flow_invoice`. If multiple rows match, confirm the
   supplier and document before choosing its ID. Call
   `documents__reconcile_flow(invoice_document_id="<document UUID>")` without a batch ID. The tool launches the
   [dbt request model](../../../app/dbt_objects/README.md) for the invoice. A batch may contain other invoices.

   For a manual reprocess, retain the existing document ID. If the extracted fields changed, replace the current
   extraction for that ID in place with `documents__replace_invoice_extraction` before rerunning dbt. The Ignite
   extraction ID is shown in `documents__search_ignite_rag` results or returned by `documents__extract_document`
   when Ignite supplies it. If the extraction is still current, reuse it.
   Preserve previous reconciliation runs in the audit history and supersede the earlier results for that invoice
   only after the new run succeeds.
4. Verify the new run ID, outcome, amount and any payment reference in Neon. Verify the Excel report is ready and
   check whether Azure SQL publication was confirmed or remains pending.

For a file-scoped test, the proposal stays waiting until `documents__approve_reconciliation_test`. Approval releases
the Excel report and then updates Azure SQL. Query `documents__reconciliation_status` with its exact run ID. New
completed tests record the cache source and available invoice IDs in `invoice_inputs`. Older tests have no recorded
input provenance.

## What must be ready

Desktop and hosted MCP requests call the same reconciliation implementation.
### MCP tests in Cursor

Use only the `ignite-autopilot` project server in `.cursor/mcp.json`.
From the repository root, run the following check with standard Python, Git and an authenticated Azure CLI.
You do not need to install Ignite Autopilot or any Python packages.

```powershell
python scripts/check_apim_mcp.py
```

The check compares the ready Container Apps image with the SHA of `origin/main`, discovers tools through APIM
and reads the current status. Use `--test-id <UUID>` to check an existing test. The script neither starts a
reconciliation nor approves a proposal. Stop if the revision differs or the remote MCP server fails to respond.
Do not switch to the local MCP server.

The script queries Key Vault on every run and never saves credentials to files. If Cursor still lacks the HTTP
profile variables, close it completely and run `python scripts/check_apim_mcp.py --open-cursor` from an
external terminal. This passes the service credentials to the new Cursor process. Manage the personal approval
credential separately. Server updates do not require reinstalling the client.

On the deployed server, Python invokes `dbt run` for each stage using the request materialization and reads the
result for the corresponding UUID. Unit tests and isolated PostgreSQL tests continue to run without shared services.

For a complete hosted run with the normal completion email, start the task
through `/mcp/agent` and poll its run ID. `/mcp/documents` also exposes
`reconcile_flow` directly for callers that manage their own run lifecycle.
The hosted node reconciles sources it can reach from the cloud. Desktop-local
files and SQL Server sources are available to the desktop run.

For hosted MCP clients with local documents, call `upload_file` once for each
user-authorized file and pass the returned IDs as `upload_ids` to `start_task`.
The files are held in the private `mcp-staging` Blob container. The agent
downloads only the referenced files at task start. Provision the staging
container and its managed-identity role with the payment-ingestion Bicep before
testing. Event Grid continues to watch `raw-documents`.

Use `reconciliation_status` with the Neon reconciliation UUID from the output
to look up results after an engine restart. It reports the stored counts,
workbook readiness, and Azure publication queue state. Gmail delivery is
handled by the run notifier and is not recorded in the reconciliation history.
Synthetic tests continue to require cached invoice rows with the same SHA-256
as the uploaded file. Use the local ledger, a shared Neon document, or the
[test-only extraction cache](../../../app/dbt_objects/sql/conciliacion_pagos/07_test_invoice_extraction_cache.sql).
Populate that cache only with hashes verified against the original fixture and
its saved extraction. Cache links do not register files in the operational queue.

For AutoPilot on Azure Container Apps, bind the Key Vault secret
`AUTOPILOT-RECONCILIATION-AZURE-SQL` to the deployment. Use an encrypted ODBC
connection string without authentication parameters. Grant the assigned managed
identity access to the Azure mirror tables, and apply the mirror DDL as a
database administrator before enabling publication. Build both Neon dbt
extraction export views before deploying desktop or MCP writers.

1. The Autopilot and Ignite Chat PRs are merged to `main`. The Autopilot ACA deployment for that commit is healthy;
   ACA remains scale `0–1`. Run updated Autopilot and Ignite Chat desktop code (the current source checkouts at `main`,
   or newly built installers). The desktop reconciliation and Chat display are local; updating ACA alone does not
   update either desktop app.
2. The ACA deployment has `AUTOPILOT_BLOB_INGESTION_ENABLED=true` and the correct
   `AUTOPILOT_BLOB_ACCOUNT_URL`. These are GitHub Actions variables consumed by `.github/workflows/deploy-aca.yml`;
   changing them requires a subsequent deployment. The private `raw-documents` container is the default.
3. The payment-ingestion Function has been published to its Flex Consumption app (2,048 MB), and the Event Grid
   subscription targets its `process_blob_created` function. The current `main` workflows deploy the Autopilot
   container but do **not** publish this Function or create its Event Grid subscription. Use the deployment order in
   [`functions/payment_ingestion/README.md`](../../../functions/payment_ingestion/README.md). The operator commands are:

   ```powershell
   $schedule = python scripts/azure/payment_ingestion/recovery_schedule.py
   if ($LASTEXITCODE -ne 0 -or !$schedule) { throw "Invalid reconciliation schedule" }
   az deployment group create --resource-group IgniteAutopilot `
     --template-file scripts/azure/payment_ingestion/main.bicep `
     --parameters storageAccountName=<globally-unique-name> `
       "recoverySchedule=$schedule" `
       functionAppName=<function-app-name> `
       igniteApiUrl=<Ignite-API-base-URL> `
       autopilotUploaderPrincipalId=<Autopilot-managed-identity-principal-id>
   if ($LASTEXITCODE -ne 0) { throw "Function settings deployment failed" }

   Push-Location functions/payment_ingestion
   func azure functionapp publish <function-app-name>
   Pop-Location

   az deployment group create --resource-group IgniteAutopilot `
     --template-file scripts/azure/payment_ingestion/event_subscription.bicep `
     --parameters storageAccountName=<globally-unique-name> `
       functionAppName=<function-app-name>
   ```

   Read the Bicep outputs for the Blob account URL and verify the Function app's deployed settings and identity
   permissions before enabling the ACA uploader. Do not put database URLs or API keys in command arguments.
4. The runtime DDL pair `ignite_flow_schema.sql` and `ignite_flow_constraints.sql` under `app/dbt_objects/sql/conciliacion_pagos/` has been applied to Neon. The Function has resolved Key Vault
   references for Neon and Ignite API, and its managed identity can read the private Blob container.
5. Ignite API is healthy and its `IGNITE_API_KEY` is valid. Use only synthetic documents and a dedicated test Gmail
   mailbox. Do not put credentials, real supplier data or real account numbers in the fixtures.
6. Autopilot desktop is online with its payment reconciliation routine enabled and the local payment and invoice
   reconciliation sources available. Use the six configured desktop-local windows from
   `AUTOPILOT_RECONCILE_TIMES`: **03:00, 08:00, 12:00, 16:00, 19:00 and 00:00 PC time**. Keep the PC and Autopilot
   running through the selected window; this schedule is not a Function timer.
7. The dedicated Prompt agent `ignite-reconciliation-advisor` is available in Foundry project `juliancuray-7914` with its
   current model deployment. The reconciliation instruction and bounded case payload are sent for each review request
   by Autopilot. `scripts/ci/deploy-autopilot-aca.sh` grants the Container App identity `foundry_reconciliation.required_role_definitions` on the project in `AUTOPILOT_FOUNDRY_PROJECT_ENDPOINT`. The Azure CLI user signed in on the desktop
   needs that same project access.
8. Set `AUTOPILOT_FOUNDRY_REVIEW_ENABLED=true` in the local Autopilot user `.env` before starting Autopilot. The
   versioned default stays `false`; restart the engine so the local MCP documents server loads the override. This
   scheduled reconciliation calls Foundry locally, using the signed-in desktop identity.

## Synthetic documents

Attach these four files in `docs/e2e/fixtures/` to one new email sent to the dedicated test mailbox:

- `FACTURA_E2E-FAC-2026-001.txt` — synthetic invoice for **S/ 1,180.00**.
- `COMPROBANTE_E2E-FAC-2026-001.txt` — synthetic payment for the same amount and invoice reference.
- `E2E_LOCAL_FOUNDRY_REVIEW_FACTURA_FAC-2026-004.txt` — local-only synthetic invoice for **S/ 500.00**.
- `E2E_LOCAL_FOUNDRY_REVIEW_COMPROBANTE_FAC-2026-004.txt` — local-only synthetic payment for **S/ 480.00** with the invoice reference.

The `E2E_LOCAL_*.txt` files are intentionally ignored by Git. Keep them on the E2E operator's machine and do not add
them to the PR. The FAC-2026-004 mismatch is deliberate: it should produce a deterministic `review` pair and invoke
Foundry, while FAC-2026-001 remains a deterministic match.

Use a subject such as `E2E invoice and payment receipt FAC-2026-001`. The attachment names, subject and content contain
payment keywords accepted by the inbox filter. Send the email only after the mailbox baseline step below.

### Synthetic reconciliation sources

The active ERP and bank sources do not contain these test invoice numbers. For a positive end-to-end reconciliation,
load the dbt seeds into Neon’s dedicated `autopilot_e2e` schema. They contain only synthetic records for FAC-2026-001
through FAC-2026-004; do not use them as production sources:

- `app/dbt_objects/seeds/conciliacion_pagos/neon/e2e_facturas.csv` — invoice registry (`role="invoices"`).
- `app/dbt_objects/seeds/conciliacion_pagos/neon/e2e_pagos.csv` — outgoing bank payments (`role="payments"`).

With the Neon credentials available through the existing Azure Key Vault flow, run:

```powershell
cd app/dbt_objects
.\run_dbt.ps1 -Target neon -Command "seed --select e2e_facturas e2e_pagos"
.\run_dbt.ps1 -Target neon -Command "test --select e2e_source_pairs"
.\run_dbt.ps1 -Target neon -Command "run-operation registrar_fuentes_e2e_neon"
```

The dbt operation registers `neon:autopilot_e2e.e2e_facturas` as invoices and
`neon:autopilot_e2e.e2e_pagos` as payments in `ignite_flow.reconciliation_sources`, **disabled**; it can be rerun safely.
Before the E2E run, call `documents__register_reconciliation_source` with `kind="database"`, each exact Neon location,
its label and role to enable them. Autopilot should read four invoices and four payments. The fourth pair is set up
so FAC-2026-004 totals S/ 500.00 and its referenced payment is S/ 480.00; its deterministic score is in the review
band. After the test, call
`documents__unregister_reconciliation_source` for each location; disabling preserves run/source audit history. The
synthetic bank rows allow deterministic matches even when an extracted receipt has no readable amount.

## Run sequence

1. **Merge and prepare both clients.** Merge the reviewed Autopilot and Ignite Chat PRs to `main`; wait for the
   Autopilot ACA deploy workflow to finish successfully and confirm the deployed `/health` endpoint. Run or install
   the updated Autopilot and Ignite Chat desktop code before submitting test mail. The Function and Event Grid
   subscription must already be published/configured separately (prerequisite 3).
2. **Prime the Gmail cursor.** At the first scheduled window after deployment, let Autopilot run one inbox pass before
   sending the test email. On its first run, the inbox stores the latest Gmail UID and deliberately skips historical
   mail. Check that this pass did not ingest old messages.
3. **Submit the synthetic email.** Send the new message with all four attachments to the test mailbox after the cursor
   has been initialized.
4. **Wait for the next schedule window.** Keep the PC and Autopilot running until the next of the six configured
   windows (03:00, 08:00, 12:00, 16:00, 19:00, 00:00 PC time). This invokes the cloud `payments__process_payment_inbox`
   tool, wakes the ACA app if it has scaled to zero, validates the message and uploads accepted files to Blob Storage.
5. **Wait and reconcile on the desktop.** The scheduled routine invokes `documents__reconcile_flow` after intake.
   Reconciliation waits up to 10 minutes for pending Blob/Event Grid extractions, then records a `waiting` run rather
   than reconciling a partial batch. Check `flow_status` and the SQL queries in
   [`../../../app/dbt_objects/sql/conciliacion_pagos/payment-flow-observability.sql`](../../../app/dbt_objects/sql/conciliacion_pagos/payment-flow-observability.sql)
   for delivery and extraction status. A completed run records every evaluated document, including unmatched and
   unusable documents; the report shows the match, review, pending, unidentified and missing-data outcomes. If a
   delivery fails or the bounded wait expires, fix that cause and invoke reconciliation once for the same batch; the
   SHA-256/message idempotency prevents duplicate extraction. Confirm FAC-2026-001 is matched, FAC-2026-004 is in
   `review`, its extraction has `foundry_status='completed'`, and Ignite Chat can read the advisory from Neon. The
   Foundry recommendation must not change the deterministic `review` outcome.
6. **Repeat once for idempotency.** Re-run inbox processing without changing the email. It should not create a second
   extraction for the same message/attachment SHA-256. Compare `times_received`, event `attempt`, and extraction row
   counts. Do not send repeated copies unless specifically testing duplicate-file behavior.

## Evidence and bottleneck checks

For each document, record the email arrival time, Neon document creation time, Blob event time, Event Grid receive and
completion times, Ignite API duration, and reconciliation run duration. The SQL file reports those stages without
returning email bodies or file contents. Function logs in Application Insights provide invocation failures and
retry details; Neon `event_deliveries.error` and `attempt` show durable recovery state. Event Grid dead letters are a
separate failure path and should be empty for this clean run.

Investigate a delay in this order: desktop schedule/Autopilot logs → ACA `/health` and container logs → Blob object
metadata → Event Grid delivery metrics/dead-letter container → Function invocation logs → Neon event/status rows →
Ignite API job status/logs → desktop reconciliation source reads. The scheduled routine stops after a failed
prerequisite, so it never reports downstream reconciliation as complete when intake failed. Run 2–3 sequential sample
pairs first; only after those pass should the POC increase concurrency.

## POC boundaries

- Foundry is enabled only in the local Autopilot user's environment for this run. The versioned default remains
  disabled; the run checks the agent without changing that default or granting Foundry access to Neon.
- The synthetic Neon seed tables are test-only and intentionally separate from the active SQL Server ERP/bank sources.
- Application Insights resources are provisioned for the Function, but Autopilot engine telemetry is not yet wired
  there. Use Neon stage timings plus the respective service logs for this POC.
- The Function checks for stalled deliveries at the six Lima reconciliation times above, even if the PC is off.
  Event Grid still delivers new uploads immediately. A stalled event becomes eligible after five minutes and
  may wait up to five more hours for the next scheduled check.
- Keep the test mailbox and all artifacts synthetic. Remove the test email and test rows only through the agreed
  cleanup procedure; do not truncate shared Neon schemas.
