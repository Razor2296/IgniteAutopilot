# Payment flow E2E POC

This runbook exercises a synthetic invoice and payment receipt from Gmail through Blob Storage, Event Grid, the Azure
Function, Ignite API and Neon, then reconciles the extracted documents on the Autopilot desktop. It does not send
messages or deploy resources; an operator performs those actions after checking the target mailbox and subscription.

## What must be ready

1. The Autopilot PR is merged to `main`; the ACA deployment for that commit is healthy. ACA remains scale `0–1`.
   The desktop's scheduled routine wakes the cloud node; the desktop also offers an on-demand run.
2. The ACA deployment has `AUTOPILOT_BLOB_INGESTION_ENABLED=true` and the correct
   `AUTOPILOT_BLOB_ACCOUNT_URL`. These are GitHub Actions variables consumed by `.github/workflows/deploy-aca.yml`;
   changing them requires a subsequent deployment. The private `raw-documents` container is the default.
3. The payment-ingestion Function has been published to its Flex Consumption app (2,048 MB), and the Event Grid
   subscription targets its `process_blob_created` function. The current `main` workflows deploy the Autopilot
   container but do **not** publish this Function or create its Event Grid subscription. Use the deployment order in
   [`functions/payment_ingestion/README.md`](../functions/payment_ingestion/README.md). The operator commands are:

   ```powershell
   az deployment group create --resource-group IgniteAutopilot `
     --template-file scripts/azure/payment_ingestion/main.bicep `
     --parameters storageAccountName=<globally-unique-name> `
       functionAppName=<function-app-name> `
       igniteApiUrl=<Ignite-API-base-URL> `
       autopilotUploaderPrincipalId=<Autopilot-managed-identity-principal-id>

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
4. The additive `app/config/sql/ignite_flow_schema.sql` has been applied to Neon. The Function has resolved Key Vault
   references for Neon and Ignite API, and its managed identity can read the private Blob container.
5. Ignite API is healthy and its `IGNITE_API_KEY` is valid. Use only synthetic documents and a dedicated test Gmail
   mailbox. Do not put credentials, real supplier data or real account numbers in the fixtures.
6. Autopilot desktop is online with its payment reconciliation routine enabled and the local payment and invoice
   reconciliation sources available. Use the six configured desktop-local windows from
   `AUTOPILOT_RECONCILE_TIMES`: **03:00, 08:00, 12:00, 16:00, 19:00 and 00:00 PC time**. Keep the PC and Autopilot
   running through the selected window; this schedule is not a Function timer.

## Synthetic documents

Attach both files in `docs/e2e/fixtures/` to one new email sent to the dedicated test mailbox:

- `FACTURA_E2E-FAC-2026-001.txt` — synthetic invoice for **S/ 1,180.00**.
- `COMPROBANTE_E2E-FAC-2026-001.txt` — synthetic payment for the same amount and invoice reference.

Use a subject such as `E2E factura y comprobante FAC-2026-001`. The attachment names, subject and content contain
payment keywords accepted by the inbox filter. Send the email only after the mailbox baseline step below.

## Run sequence

1. **Merge and wait for deployment.** Merge the reviewed PR to `main`; wait for the Autopilot ACA deploy workflow to
   finish successfully and confirm the deployed `/health` endpoint before submitting test mail. The Function and
   Event Grid subscription must already be published/configured separately (prerequisite 3).
2. **Prime the Gmail cursor.** At the first scheduled window after deployment, let Autopilot run one inbox pass before
   sending the test email. On its first run, the inbox stores the latest Gmail UID and deliberately skips historical
   mail. Check that this pass did not ingest old messages.
3. **Submit the synthetic email.** Send the new message with both attachments to the test mailbox after the cursor
   has been initialized.
4. **Wait for the next schedule window.** Keep the PC and Autopilot running until the next of the six configured
   windows (03:00, 08:00, 12:00, 16:00, 19:00, 00:00 PC time). This invokes the cloud `payments__process_payment_inbox`
   tool, wakes the ACA app if it has scaled to zero, validates the message and uploads accepted files to Blob Storage.
5. **Wait and reconcile on the desktop.** The scheduled routine invokes `documents__reconcile_flow` after intake.
   Reconciliation waits up to 10 minutes for pending Blob/Event Grid extractions, then records a `waiting` run rather
   than reconciling a partial batch. Check `flow_status` and the SQL queries in
   [`../app/dbt_objects/sql/conciliacion_pagos/payment-flow-observability.sql`](../app/dbt_objects/sql/conciliacion_pagos/payment-flow-observability.sql)
   for delivery and extraction status. A completed run records every evaluated document, including unmatched and
   unusable documents; the report shows the match, review, pending, unidentified and missing-data outcomes. If a
   delivery fails or the bounded wait expires, fix that cause and invoke reconciliation once for the same batch; the
   SHA-256/message idempotency prevents duplicate extraction.
7. **Repeat once for idempotency.** Re-run inbox processing without changing the email. It should not create a second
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

- The Foundry review-agent call is not connected to a live destination, so this run tests deterministic reconciliation
  and human review of its report only.
- Application Insights resources are provisioned for the Function, but Autopilot engine telemetry is not yet wired
  there. Use Neon stage timings plus the respective service logs for this POC.
- The Function's five-minute recovery timer is independent of the desktop's six scheduled reconciliation runs.
- Keep the test mailbox and all artifacts synthetic. Remove the test email and test rows only through the agreed
  cleanup procedure; do not truncate shared Neon schemas.
