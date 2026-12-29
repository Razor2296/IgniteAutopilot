# Payment reconciliation

This use case matches supplier invoices with bank transactions. It preserves evidence in Neon, records owner decisions and publishes verified results to Azure SQL.

## MCP execution

The [documents server](../../../app/mcp_servers/business/documents_server.py) keeps the public tool names and dispatches mixed inbox files. [Shared document processing](../../../app/mcp_servers/business/documents.py) handles extraction, contracts and images. The [payment package](../../../app/mcp_servers/business/conciliacion_pagos/) owns the tool implementations, payment inbox, reconciliation, Neon persistence, Foundry review and Azure SQL publication. The payment tools register receipt amount recovery for `comprobante_pago` documents. They supply an invoice cache lookup only for cached invoice tests. The [backend handler](../../../app/backend/processes/conciliacion_pagos/handler.py) interprets the results.

## Parameters

[Payment settings](../../../app/config/use_cases/conciliacion_pagos/modules.json) cover inbox limits, matching, flow storage, Foundry review, mirror batches, report parsing and email cards. See [configuration precedence](../../../README.md#configure-a-use-case) for machine overrides. The registered email ID `reconciliation` maps to the package `conciliacion_pagos`.

## Workflow and operations

| Guide | Use it to |
|---|---|
| [Architecture and document lifecycle](payment-architecture.md) | Trace scheduled and manual runs and review deployment findings. |
| [Gmail event flow](payment-event-flow.md) | Follow attachments through Blob Storage, Event Grid and the [ingestion function](../../../functions/payment_ingestion/README.md). |
| [Foundry review agent](foundry-reconciliation-agent.md) | Check the review inputs, recommendations and evaluation criteria. |
| [End-to-end test guide](e2e-payment-flow.md) | Verify the hosted connection, prepare synthetic inputs and check outcomes. |
| [End-to-end review](payment-e2e-review.md) | Review completed work, notification recovery and remaining checks. |
| [Owner approvals](../../shared/owner-approvals-provisioning.md) | Configure identities and verify approval behavior. |

## Data and implementation

- [Business model and lineage](../../dbt/negocio/conciliacion_pagos/README.md) and [dbt project guide](../../../app/dbt_objects/README.md)
- [Data governance and migration checks](../../dbt/gobernanza/README.md) and [operational data contract](../../shared/operational-cases-data.md)
- [Agent instructions](../../../app/config/prompts/conciliacion_pagos/agent.md) and [Foundry request](../../../app/config/prompts/conciliacion_pagos/foundry_reconciliation_request.md)

The [handler](../../../app/backend/processes/conciliacion_pagos/handler.py) interprets tool results and validates decisions.
The [gateway](../../../app/backend/processes/conciliacion_pagos/gateway.py) handles saved proposals.
The [settings](../../../app/backend/processes/conciliacion_pagos/settings.py) and [notification schema](../../../app/backend/processes/conciliacion_pagos/schemas.py) define the case configuration and data.
The [email renderer](../../../app/backend/processes/conciliacion_pagos/email.py) prepares the content for the shared delivery system.

Return to the [documentation index](../../README.md).
