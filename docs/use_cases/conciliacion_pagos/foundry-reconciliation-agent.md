# Foundry reconciliation review agent

## Purpose

The agent reviews extracted invoice/payment fields alongside deterministic candidate evidence from Neon and returns
explainable suggestions for a human to review. It never writes to the ERP, marks a reconciliation complete, sends
payments, or replaces the existing score-based reconciliation.

## Input contract

Send only the fields needed to compare documents: document kind, amount, currency, dates, invoice/reference number,
counterparty, and a bounded list of candidate rows from the current reconciliation batch. Do not send original files,
full email bodies, sender addresses, account numbers, tax IDs, or unrelated customer records. The owner approved use
of the existing `juliancuray-7914` Foundry project with this bounded payload. When reviewing operational results,
Autopilot can add up to three prior completed, report-ready outcomes per case from Neon. It matches the exact
invoice document or file hash, or the exact payment document and payment identity. Test runs never read this
operational history.

## Output contract

The agent returns JSON with `recommendation` (`suggested_match`, `review`, or `no_match`), candidate IDs, a confidence
number between 0 and 1 that reflects the supplied evidence,
supporting evidence, concerns, a short explanation, an actionable next step, and any cited Neon evidence references.
Autopilot stores the response and agent metadata in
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
configuration uses the dedicated `ignite-reconciliation-advisor` for the payment reconciliation use case. It returns bounded advice for
matches, review pairs, pending invoices and unidentified payments. The call is advisory and fail-open: a timeout, missing agent, invalid
response, or unavailable permission does not prevent the deterministic reconciliation from completing.

The cloud identity `id-ignite-autopilot` calls this agent from Container Apps. `scripts/ci/deploy-autopilot-aca.sh` grants `foundry_reconciliation.required_role_definitions` on the project in `AUTOPILOT_FOUNDRY_PROJECT_ENDPOINT`, using `role_scope_template`. Those roles let the identity invoke the saved agent, call the project Responses API, and create and delete the short-lived review conversation. The desktop Azure CLI user needs the same project access. Autopilot does not create or refresh
agents at runtime. Do not overwrite the saved agent's instructions without reviewing the impact on its existing
orchestration uses.

Historical evidence contains only the outcome, date, score, supersession flag and whether it refers to the same
payment. Autopilot performs the bounded query and strips document IDs, hashes, and payment identities before the call.
The advisor receives no Neon credentials or SQL tool. Historical evidence and next steps appear in the Foundry Excel
sheet. Autopilot preserves the current dbt outcome and continues without history if Neon lookup fails.

For unresolved operational outcomes with valid advice, Autopilot saves the case in
`ignite_flow.reconciliation_runs.foundry_reviews` and sends the owner a review notice through its normal task
notifications. The notice identifies the run and case and explains the dbt outcome and proposed next step.
The owner can ask Autopilot to open the run or specify the run, case, approve or reject, and a reason. Recording the
decision requires the normal owner approval card even if the task uses Approve for me. The reason is redacted and
the decision is recorded once with its timestamp. Approval acknowledges the suggestion and does not execute it.
A file test waits for one owner decision through `documents__approve_reconciliation_test` before its Excel report is released and before Azure SQL is updated. That decision does not execute a Foundry suggestion. Case-by-case Foundry decisions stay on operational runs.

## Evaluation

The POC evaluation (2026-12-12) sent three synthetic cases to `ignite-reconciliation-advisor` through
`review_candidates`: a match, an amount mismatch on the same invoice reference, and an unidentified payment. Each
answer was checked for the expected recommendation, an explanation of the dbt outcome, a concrete next step, amounts
taken only from the supplied evidence, and no invented history references. All 15 checks passed:

| Case | dbt outcome | Advice | Confidence |
| --- | --- | --- | --- |
| Match | matched | `suggested_match` | 0.95 |
| Amount mismatch | review | `review` (partial payment or deduction) | 0.40 |
| Unidentified payment | unidentified | `review` (find remittance and candidate invoices) | 0.35 |
