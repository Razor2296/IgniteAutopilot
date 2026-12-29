# End-to-end payment reconciliation

This review covers the local changes on the `Develop` branch as of December 16, 2026. Verification in Azure is still pending.

## Fixes and scope

### Ingestion and pending approval notifications

The [payment tool module](../../../app/mcp_servers/business/conciliacion_pagos/tools.py) emits an event when it finishes the first reconciliation for a batch. [MCPHost](../../../app/backend/tools/mcp_host.py) consumes the event on the originating node. The [payment handler](../../../app/backend/processes/conciliacion_pagos/handler.py) resolves the payments alias and chooses the publication tool for a saved approval. For HTTP connections, the server handles delivery. When a concurrent call reuses a previous summary, the document server strips the original event to prevent a duplicate notification. [ActivityLog](../../../app/backend/integrations/activity.py) queues the notification before returning.

### Proposal line items

[Invoice validation](../../../app/mcp_servers/business/conciliacion_pagos/reconciliation.py) runs dbt even when the configured invoice source returns no records. Invoices missing from the ERP stay out of payment matching but appear in the Excel workbook and the proposal submitted for approval. The [email](../../../app/backend/processes/conciliacion_pagos/email.py) and [approval panel](../../../app/frontend/js/app.js) distinguish invoices missing from the ERP, bank fees, invoices with no amount due, and incomplete records. Each subtotal covers one category and currency.

### Traceability

The batch links incoming documents to the reconciliation. For scheduled ingestion, the proposal uses the batch creation time. Corrections, tests, and manual reconciliations retain their own start times. Emails, approval cards, and status queries share a 12-character reference derived from the run ID. The original file's SHA-256 hash identifies duplicates. The sender checks the workbook against its approved checksum before attaching it.

### Email recovery

The engine saves the [local queue entry](../../../app/backend/integrations/activity.py) and the node's activity record in one SQLite transaction. On startup, it recovers queued notifications and applies the [configured retry limit](../../../app/config/modules.json). The deduplication key includes the run, decision type, case, status, and recipient. A final decision cancels any pending approval notice still in the queue. Once delivery is confirmed, the engine clears the message content and retains the key to prevent resending.

Recovery requires the node's activity database and any approved workbook. Replacing a container that uses ephemeral storage can erase the queue. The proposal in Neon and the notification in SQLite are saved in separate transactions. An interruption between those writes can cause a missed email. An interruption after SMTP acceptance but before local confirmation can cause a duplicate. The system cannot guarantee exactly-once delivery across nodes.

## Workflow and checkpoints

```mermaid
flowchart TD
    Mail[Gmail] --> Intake[MCP ingestion and deduplication]
    Intake -->|Blob enabled| Blob[Blob Storage]
    Blob --> Grid[Event Grid] --> Fn[Azure Function]
    Fn --> API[Ignite API]
    Fn -->|Error| Recovery[Retries and exhausted events]
    Recovery -->|Recoverable| Fn
    Intake -->|Direct extraction| API
    Manual[Files and MCP uploads] --> Local[Cache or direct extraction]
    Local -->|New extraction| API
    API --> Neon[(Neon · documents and extractions)]
    External[External extractions] --> Neon
    Neon --> Rules[dbt · amounts, validation, and matching]
    ERP[ERP and payment sources] --> Rules
    Local -->|Data available| Rules
    Rules -->|Selected cases| Advisory[Foundry recommendations]
    Advisory --> Draft
    Rules --> Draft[Saved proposal and private Excel draft]
    Draft -.-> Pending[Pending approval email]
    Draft --> Human{Owner decision}
    Human -->|Reject| Rejected[Record rejection without publishing]
    Human -->|First approval| Hold[Keep workbook private and rotate decision token]
    Hold --> Second{Different approver at the same level}
    Second -->|Reject| Rejected
    Second -->|Confirm| Approved[Verify evidence, save results, and release Excel]
    Approved -->|Mirroring enabled| Mirror[dbt · Azure SQL]
    Mirror -->|Failure| Retry[Retry publication for the same run]
    Retry --> Mirror
    Mirror -->|Verified| Dashboard[Dashboard updated]
    Approved -.-> Final[Decision email]
    Rejected -.-> Final
```

Dotted arrows indicate notifications that depend on configuration and successful delivery. Test runs use cached extractions and explicitly supplied payments. Manual proposals require Neon for shared decision tracking. Legacy offline drafts cannot be released locally. An inaccessible source or failed extraction can stop processing before the system creates a proposal or sends a decision email.

| Area in the original diagram | Evidence and limitations |
|---|---|
| Access and approval | The [APIM policy](../../../scripts/azure/apim-forward-owner-token.policy.xml) covers Autopilot. The [server](../../../app/server/main.py#L365) handles decisions on saved proposals. Owners can respond through the desktop app or MCP. The review did not confirm that every user goes through Ignite Chat or that all three route prefixes shown are published. |
| Ingestion and recovery | [Neon constraints](../../../app/dbt_objects/sql/conciliacion_pagos/ignite_flow_constraints.sql), the [Event Grid subscription](../../../scripts/azure/payment_ingestion/event_subscription.bicep), and the [Azure Function](../../../functions/payment_ingestion/function_app.py#L508) support document processing. The function checks document content and status. A timer recovers stalled events. Reconciliation then requires another workflow pass. |
| Data and decisions | [Python](../../../app/mcp_servers/business/conciliacion_pagos/reconciliation.py#L604) runs the [dbt model](../../../app/dbt_objects/models/conciliacion_pagos/neon/intermediate/int_ejecutar_conciliacion.sql) for each request. Python also filters sources, assembles line items, calculates email totals, and supports older proposals. The four layers in the diagram are conceptual. |
| Advice and publication | [Foundry](../../../app/mcp_servers/business/conciliacion_pagos/tools.py) provides recommendations before the proposal is saved. [Operational approval](../../../app/mcp_servers/business/conciliacion_pagos/flow_store.py#L704) verifies evidence and records the result. The [Azure SQL mirror](../../../app/mcp_servers/business/conciliacion_pagos/reconciliation_mirror.py) tracks publication separately. Approving a Foundry recommendation does not settle payments. |
| Telemetry and isolation | The code tracks [service usage](../../../app/mcp_servers/business/usage.py) and [extraction tokens and duration](../../../functions/payment_ingestion/function_app.py#L257). The reviewed schema enforces global uniqueness for document SHA-256 hashes. The review did not establish tenant isolation, complete distributed tracing, or ROI calculations per run. |
| Deployment | [GitHub Actions](../../../.github/workflows/deploy-aca.yml) deploys to Azure Container Apps. [Bicep](../../../scripts/azure/payment_ingestion/main.bicep) declares managed identity, permissions, and infrastructure references. Azure DevOps, AKS, private networking, and the live production configuration remain unverified. |

## Remaining end-to-end checks

1. Submit the same synthetic attachment twice and replay the event. Verify that this produces one document, one effective extraction, one proposal, and one notification. Repeat with manual ingestion and with an event that has exhausted its retries.
2. Compare live dbt results with the owner's approval view, the Excel workbook, and both HTML and plain-text emails. Include two currencies, an empty extraction, missing fields, an invoice absent from the ERP, a zero total, and an unidentified payment.
3. Restart the engine before making a decision. Approve the proposal the next day and reject a separate run. Check the date, reference, decision maker, and reason. Verify that a second decision is blocked and that rejection keeps the workbook private and prevents publication.
4. Simulate separate SMTP and Azure SQL outages. Confirm that recovery preserves the original decision and results. Correct an invoice and verify that the previous history remains available.

Local tests simulate SMTP delivery, event replay, and engine restarts. No messages were sent or resources deployed.
