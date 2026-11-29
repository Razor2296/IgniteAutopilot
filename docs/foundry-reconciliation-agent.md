# Foundry reconciliation review agent

## Purpose

The agent reviews extracted invoice/payment fields alongside deterministic candidate evidence from Neon and returns
explainable suggestions for a human to review. It never writes to the ERP, marks a reconciliation complete, sends
payments, or replaces the existing score-based reconciliation.

## Input contract

Send only the fields needed to compare documents: document kind, amount, currency, dates, invoice/reference number,
counterparty, and a bounded list of candidate rows from the current reconciliation batch. Do not send original files,
full email bodies, sender addresses, account numbers, tax IDs, or unrelated customer records. The Foundry project and
its data-processing location must be explicitly approved before wiring this payload to a live agent.

## Output contract

The agent returns JSON with `recommendation` (`suggested_match`, `review`, or `no_match`), a list of candidate IDs,
confidence values, supporting evidence, concerns, and a short explanation. Autopilot stores the response and the
agent/service metadata in `ignite_flow.extractions.foundry_recommendation`; it does not apply it. The deterministic
dbt/reconciliation result remains the source of truth. Ignite Chat can present the recorded suggestion for human
review in a later integration.

## Operational metadata

`ignite_flow.service_resources` records the configured service identity, region, SKU and safe configuration metadata.
Per-document metadata records the Event Grid delivery, Function App runtime/plan/memory, and Blob object reference.
Secrets and raw source content are excluded from these metadata records.

The live Foundry call is intentionally not wired until the destination project has been approved for the payment data
listed above.
