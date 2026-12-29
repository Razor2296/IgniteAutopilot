# Ignite Autopilot documentation

## Shared platform

| Guide | What it covers |
|---|---|
| [Architecture](shared/architecture.md) | Components, task execution, approvals, configuration and deployment |
| [Owner approval setup](shared/owner-approvals-provisioning.md) | Key Vault, APIM, MCP clients and identity checks |
| [Operational data contracts](shared/operational-cases-data.md) | Intake, review and traceability across use cases |
| [dbt data model](dbt/README.md) | Business models and shared operational lineage |
| [Business models by layer](dbt/negocio/README.md) | Sources, staging, intermediate models and reports for each case |
| [Shared operations](dbt/operacion.dbml) | Neon document flow, Ignite API data and reporting views |

## Use cases

- [Payment reconciliation](use_cases/conciliacion_pagos/README.md) covers ingestion, matching, approvals, publication, governance and end-to-end tests.

## Backend map

The [agent](../app/backend/processors/agent.py) runs chat tasks. The [scheduler](../app/backend/integrations/scheduler.py) coordinates automated routines. Both look up fully qualified MCP tool names in the [process registry](../app/backend/processes/registry.py). The [activity log](../app/backend/integrations/activity.py) manages retries and the [notifier](../app/backend/integrations/notifier.py) sends email.

Each use case has its own package under `app/backend/processes/` with the same name as its dbt folder. Export `handler` using the [shared contract](../app/backend/processes/contracts.py) and register the package once in `registry.USE_CASES`. Email and saved-task modules are optional. Mirror the package structure under `app/tests/unit/processes/`.

Update these documents in the same pull request as changes to the architecture or dbt models.
