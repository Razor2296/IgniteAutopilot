# Operational cases, end to end

This is the data contract for an operational case such as payment reconciliation. dbt documents it and tests it. The pipeline does not grow a second copy of the rules in application code.

The target picture is the architecture shared on 16 December 2026: people and systems enter through Azure API Management; documents arrive by email or upload; Blob Storage, Event Grid, and the Function App extract them through Ignite API into Neon; dbt transforms that evidence; Foundry advises; Ignite Chat is the human tray; the dashboard is updated only after the tray records a decision.

Two documents already split the work:

| Side | Document | What the person sees |
|---|---|---|
| Business | [docs/dbt/negocio/conciliacion_pagos](../dbt/negocio/conciliacion_pagos/README.md) | Whether each supplier invoice is paid, needs review, is still open, or is overdue, and whether a bank outflow has no invoice |
| Operation | [docs/dbt/operacion.dbml](../dbt/operacion.dbml) | The lot, the files, the run, and the tray row that Ignite Chat reads |

Business reports (`rpt_facturas_para_conciliar`, `rpt_movimientos_para_conciliar`) stay the ERP and bank sources. Operational reports (`rpt_flow_lotes`, `rpt_flow_documentos`, `rpt_flow_cruce_erp`) stay the record of what arrived and what was decided. This contract adds meaning and tests on those rows. It does not replace their current columns or their current allowed values.

## Path of one case

```mermaid
flowchart LR
    people["People and systems"] --> apim["API Management"]
    apim --> intake["Email or upload"]
    intake --> blob["Blob Storage"]
    blob --> grid["Event Grid"]
    grid --> fn["Function App"]
    fn --> ignite["Ignite API"]
    ignite --> neon["Neon"]
    neon --> dbt["dbt"]
    dbt --> foundry["Foundry advice"]
    foundry --> tray["One tray row"]
    tray --> dash["Dashboard"]
```

Event Grid pushes each new blob to the Function. The Function checks the Ignite API extraction every few seconds while a job is running. A fallback timer retries stalled deliveries at the six daily reconciliation times. Autopilot waits on the saved document state before it starts a reconciliation. Those waits read rows. They do not decide the business result.

dbt, in `int_ejecutar_conciliacion` and the business model `int_cruce_conciliacion`, is what classifies a match. Foundry may suggest a next step. A suggestion is not a payment and not a tray decision.

## 1. One lot, processed once

A lot is `ignite_flow.batches`. Its identifier is `id`, shown as `lote_id` in `stg_flow__lotes` and `rpt_flow_lotes`. Every document, message, and reconciliation run points at that identifier.

`origin` stays the channel already stored today: `email`, `chat`, `folder`, `manual`, or `ignite_api`. Reports that filter on `origen` keep working. The contract adds a start mode beside that channel, not instead of it:

| Start mode | Meaning | Typical channel |
|---|---|---|
| `scheduled` | The mailbox or timer opened the lot | `email` |
| `manual` | A person started it from chat, a folder, or an upload | `chat`, `folder`, `manual` |

The lot keeps its existing status values. A processed inbox batch can still need its first reconciliation. The scheduler skips lots with a saved operational proposal, including rejected ones. A PostgreSQL partial unique index prevents two waiting proposals for the same lot. A technical wait for extraction or an unavailable ERP source has no owner proposal and does not consume that slot.

A repeated file increments the intake count under the existing SHA-256 uniqueness rule. Corrections use an explicit new run. The earlier match records the replacement through `superseded_by_run_id`.

The [dbt run view](../../app/dbt_objects/models/conciliacion_pagos/neon/marts/rpt_flow_aprobaciones.sql) exposes one row per operational proposal. The [approval contract test](../../app/dbt_objects/tests/conciliacion_pagos/neon/assert_payment_approval_contract.sql) checks tray uniqueness, actor separation, required reasons and publication flags. Older rows may lack start metadata. Historical approvals are never backfilled with invented voters.

## 2. One tray, one row, no loops

The tray is the set of operational runs a person can open. Each item is one row in `ignite_flow.reconciliation_runs` with `status = waiting`, `es_prueba = false`, a `batch_id`, and a saved `owner_proposal` containing an approval call. Ignite Chat reads that row. It does not keep a second inbox.

Approve and reject are transitions of that same row. The [PostgreSQL guard](../../app/dbt_objects/sql/conciliacion_pagos/payment_approval.sql) locks the proposal and records votes in `approval_log`. The original JSONB proposal, practice summary and advisory records retain their established formats. A decision never creates another lot and never creates another waiting row for the same lot.

Precedence, so two people cannot bounce the same item:

| What happens | What the row does |
|---|---|
| The first approval at this level | The row stays open. Save the person, alias, level, time and reason. Rotate the call ID. Keep Excel and the dashboard on hold |
| A different person approves at the same level | Confirms the first. The row becomes `done`. The Excel report may be released. The dashboard follows that row's own publication flag |
| Same person, alternate alias, different level or stale call ID tries to confirm | Refuse the confirmation. The first vote stands |
| An authorized reviewer rejects an open proposal | Closes the row as `failed` and records that actor. The report and the dashboard stay unpublished |
| Anyone tries to approve or reject again | The row does not change. The attempt is refused because the row is no longer `waiting` |

The first valid terminal decision to commit wins. If rejection commits first, a later approval cannot reopen the proposal. If confirmation commits first, a later rejection cannot reverse it. A stale client must reload the current decision pair before the user chooses again. A confirmation does not reopen a closed row. Foundry text in `foundry_reviews` can be agreed or disagreed with a reason; that note does not flip the tray and does not settle a payment.

Practice runs (`es_prueba = true`) use the same transition, and dbt keeps them out of the operational lot and match reports.

## 3. Traceability dbt must show

Every operational run must be explainable from the views, without reading application logs.

| Question | Where it is answered |
|---|---|
| Was it automatic or manual? | Start mode `scheduled` or `manual` on the run, next to the lot's existing `origen` |
| Who executed it? | The actor stored on that run row. A scheduled start records the system identity on the same row. A person's decision records that person's alias on the same row |
| Which tray centralized it? | `batch_id` / `lote_id` on the run, the lot, and `rpt_flow_lotes` |

`rpt_flow_lotes` already shows the lot label, channel, status, and the counts of mail and documents. The separate `rpt_flow_aprobaciones` view shows start mode, initiator, lot ID, stage, both voter aliases and timestamps. For an unauthenticated task start, the initiator identifies the client or service. A channel label cannot cast a vote. See [owner enrollment](owner-approvals-provisioning.md) for the required mapping.

Ignite Chat stays read-only on these views. The write is the single transition of the tray row. The business outcome codes (`matched`, `review`, `pending`, `unidentified`, and the ERP report codes) stay the ones dbt already publishes.

## What this leaves untouched

- Business seeds, date windows, and `int_cruce_conciliacion` stay the rules of the match.
- `origin` values already in `ignite_flow.batches` stay valid.
- SHA-256 uniqueness, one extraction per document, Event Grid retries and scheduled recovery preserve one-time ingestion.
- Publishing to Azure SQL still follows the run's own `report_ready` and `azure_mirror_pending` flags. A failed publication retries that publication. It does not open the lot again.
