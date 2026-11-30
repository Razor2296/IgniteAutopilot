# Foundry reconciliation review agent

## Purpose

The agent reviews extracted invoice/payment fields alongside deterministic candidate evidence from Neon and returns
explainable suggestions for a human to review. It never writes to the ERP, marks a reconciliation complete, sends
payments, or replaces the existing score-based reconciliation.

## Input contract

Send only the fields needed to compare documents: document kind, amount, currency, dates, invoice/reference number,
counterparty, and a bounded list of candidate rows from the current reconciliation batch. Do not send original files,
full email bodies, sender addresses, account numbers, tax IDs, or unrelated customer records. The owner approved use
of the existing `juliancuray-7914` Foundry project with this bounded payload; do not expand the fields without approval.

## Output contract

The agent returns JSON with `recommendation` (`suggested_match`, `review`, or `no_match`), candidate IDs, confidence,
supporting evidence, concerns, and a short explanation. Autopilot stores the response and agent metadata in
`ignite_flow.extractions.foundry_recommendation`; it does not apply it. The deterministic dbt/reconciliation result
remains the source of truth. Ignite Chat reads the recorded suggestion from Neon and can present it for human review.

## Operational metadata

`ignite_flow.service_resources` records the configured service identity, region, SKU and safe configuration metadata.
Per-document metadata records the Event Grid delivery, Function App runtime/plan/memory, and Blob object reference.
Secrets and raw source content are excluded from these metadata records.

## Runtime integration

Autopilot calls a saved agent through the Microsoft Foundry project endpoint using `DefaultAzureCredential` (Azure
CLI locally, managed identity in the cloud). Configure `AUTOPILOT_FOUNDRY_PROJECT_ENDPOINT`,
`AUTOPILOT_FOUNDRY_RECONCILIATION_AGENT`, and explicitly enable `AUTOPILOT_FOUNDRY_REVIEW_ENABLED`. The current
configuration reuses the existing `ignite-orchestrator-agent`; the caller adds the bounded reconciliation task and
strict JSON output contract to each request. Verify that the saved agent's instructions permit this reviewer task
and produce the required JSON before the E2E. The call is advisory and fail-open: a timeout, missing agent, invalid
response, or unavailable permission does not prevent the deterministic reconciliation from completing.

For the scheduled E2E, the local Autopilot desktop runs `documents__reconcile_flow`; sign in with Azure CLI and grant
that user the Foundry Agent Consumer role on the existing `ignite-orchestrator-agent`. If reconciliation is later
moved into ACA, grant the same role to the existing Autopilot managed identity. Autopilot does not create or refresh
agents at runtime. Do not overwrite the saved agent's instructions without reviewing the impact on its existing
orchestration uses.

The data contract is intentionally limited to invoice number, amount, currency, date, counterparty, payment amount,
date, a boolean indicating whether the payment reference contains the invoice number, and the deterministic score and
reasons. Internal document IDs are used locally for persistence but removed from the agent payload. Raw documents,
email content, bank account numbers, tax IDs and unrelated rows are excluded. The Foundry identity cannot write to
Neon; Autopilot persists the validated response. Chat reads it through its existing read-only Neon context.
