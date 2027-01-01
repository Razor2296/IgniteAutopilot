# Payment ingestion Function

This Python v2 Azure Functions project consumes Blob Storage `BlobCreated` events. Gmail remains the source: Autopilot
reads and validates each email and attachment, uploads clean attachments to the private `raw-documents` container,
and Neon links the blob to the registered document by ID and SHA-256. Event Grid delivers the event to
`process_blob_created`; the Function downloads and verifies the content, calls Ignite API, and stores extraction,
delivery, and Azure service metadata in Neon. Event Grid handles delivery retries and dead-letter storage.
The fallback timer checks Neon for stalled events at 00:00, 03:00, 08:00, 12:00, 16:00 and 19:00 Lima time
(00:00, 05:00, 08:00, 13:00, 17:00 and 21:00 UTC). It runs even if the desktop is offline.
The five-minute retry age is an eligibility threshold. A newly eligible event can wait up to five hours
for the next scan, longer if the ten-document batch fills.

## Recovery schedule

Run `python scripts/azure/payment_ingestion/recovery_schedule.py` from the repository root. It reads
`AUTOPILOT_RECONCILE_TIMES` from the deployment environment or [autopilot.env](../../app/config/autopilot.env).
If the desktop uses a private override, supply the same value in the deployment environment.
The generator rejects empty or malformed schedules and combinations that would cause extra wake-ups.

Pass the generated UTC expression to Bicep as `recoverySchedule` before publishing the Function.
See the [deployment commands](../../docs/use_cases/conciliacion_pagos/e2e-payment-flow.md).
For an existing app, set `AUTOPILOT_FUNCTION_RECOVERY_SCHEDULE` before the first release using the binding.
Set `$functionAppName` to the target app name. Repeat the command whenever the desktop schedule changes.
Changing the local file alone does not update Azure.

```powershell
$schedule = python scripts/azure/payment_ingestion/recovery_schedule.py
if ($LASTEXITCODE -ne 0 -or !$schedule) { throw "Invalid reconciliation schedule" }
az functionapp config appsettings set -g IgniteAutopilot -n $functionAppName `
  --settings "AUTOPILOT_FUNCTION_RECOVERY_SCHEDULE=$schedule" --output none
if ($LASTEXITCODE -ne 0) { throw "Recovery schedule update failed" }
```

For local Core Tools, set the same variable under `Values` in the ignored `local.settings.json`.

## Infrastructure

Each instance is configured for 2,048 MB on Flex Consumption. `scripts/azure/payment_ingestion/main.bicep` provisions
Storage, the Function App, Flex plan, Application Insights, Key Vault references, managed-identity roles, and an Event
Grid system topic. The subscription is separate in `event_subscription.bicep` so it can be created only after the
Function package is published and its trigger exists.

The Function uses the APIM `/ignite` base URL for both uploads and job polling. Its identity needs
access to the Key Vault secrets `AUTOPILOT-APIM-IGNITE-KEY` and `IGNITE-API-KEY`. Verify both references
before switching traffic. For an existing direct client, stage the new subscription reference first,
deploy the client and gateway URL together, then verify a test upload before processing live mail.

Deployment order for a new environment

1. Apply `main.bicep` in the existing Autopilot resource group; supply the existing cloud uploader identity principal ID.
2. Publish this Function project to the created Function App.
3. Apply `event_subscription.bicep`.
4. Configure GitHub repository variables `AUTOPILOT_BLOB_INGESTION_ENABLED=true` and
   `AUTOPILOT_BLOB_ACCOUNT_URL` with the emitted account URL. `AUTOPILOT_BLOB_RAW_CONTAINER` defaults to
   `raw-documents`. The setting remains off in the workflow and repository defaults.
5. Ensure Neon has applied the additive `app/config/sql/ignite_flow_schema.sql` changes before turning on ingestion.

Local settings are supplied through Azure Functions Core Tools' ignored `local.settings.json`; never add secrets to it
in the repository. The Function expects Key Vault references for the Neon URL and Ignite API key in Azure.

The Function selects a concrete Ignite API template from configured filename hints; `mode=auto` is the processing-mode
setting, not a template name. The isolated Event Grid and template-routing tests run locally without Azure credentials
or Function Core Tools:
`python -m pytest -q functions/payment_ingestion/tests` from the repository root. Blob Storage event `topic` values
identify the Storage account resource; the Event Grid system topic resource ID remains separate service metadata.
