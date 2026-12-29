---
name: autopilot-notifications
description: >-
  Ignite Autopilot run-email notification rules: Autopilot as a multi-use-case
  operational framework (not reconciliation-only), general vs reconciliation
  templates, RunNotification.module, email_modules registry in modules.json,
  i18n labels, decision_mail queue, reviewer state transitions, approved report attachments and footer placement. Use when changing
  notifier.py, run_email*.html, activity_email.html, RunNotification, agent
  finish/email tagging, modules.json notifier section, i18n run_email_* keys,
  adding a new operational email module, or notification tests.
---

# Skill: Run-email notifications (Ignite Autopilot)

Do **not** change the notification system without following these rules. They keep
every Autopilot run email on the shared mockup chrome while separating business
content by module.

## Framework principle (hard rule)

Autopilot is **not** a payment-reconciliation product. It is a **framework for any
operational process**. Payment Reconciliation is only the first use case; the next
planned case is **project management** (its own dbt folder, database/schema, report
texts, and email module).

When a new operational case arrives:

1. **Keep the architecture as-is** — do not invent a parallel notification pattern,
   a second notifier, a new activity kind for “business emails”, or a restructured
   `config/` / `dbt_objects/` layout.
2. **Extend by registration** — add the case to the same `notifier.email_modules`
   registry (`modules.json`): `template`, `title_key`, `kpi_keys`, plus tool-name
   tags that set `RunNotification.module`.
3. **Add case data** — new HTML under `config/templates/`, en/es keys in
   `i18n.json`, optional `config/reports/<case>.json` for Excel/tool copy, and (for
   data) one new folder per use case under `dbt_objects/` (same rule as coding/core).
4. **Reuse chrome** — shared brand/header/KPI/card/footer mockup; case-specific
   blocks stay inside that shell (as reconciliation does today vs `general`).

Example: project management → `email_modules.project_management` (or similar id),
`templates/run_email_project_management.html`, i18n title/KPI/result keys, and
`reports/project_management.json` if it emits a workbook — **not** a new email
subsystem.

## Process ownership

Create one package per use case in `backend/processes/<case>/` matching the dbt folder name. Export `handler` in its `__init__.py`. Export `email` for custom mail and `gateway` for saved tasks. A handler-only process keeps general notifications. Import the package in `registry.py` and add it once to `USE_CASES`. For custom emails, `handler.MODULE_ID` must match the entry in `notifier.email_modules`. Keep each qualified tool in one handler. The existing payment handler reads `notifier.reconciliation_tools`. Keep deployed configuration keys stable.

- `processes/conciliacion_pagos/handler.py` parses tool results, assembles run fields and validates saved decision events. Its `ScheduledPass` tracks batch and publication references for one invocation.
- `processes/conciliacion_pagos/email.py` selects eligible decision mail and supplies payment copy, cards and the payment template. Keep the template path aligned with `modules.json`.
- `processes/conciliacion_pagos/schemas.py` extends `RunNotification` with `PaymentNotification`. Use `registry.notification` for new and retried messages to preserve flat SQLite payloads. The payment handler supplies the queue key and suppression rules through `delivery_policy`. The renderer owns attachment eligibility, batch labels and diagnostic detection.
- `integrations/notifier.py` owns shared rendering, attachment checks and SMTP. `integrations/activity.py` owns SQLite persistence, applies the supplied suppression policy and retries delivery.

## Architecture (do not bypass)

```
AgentRunner._finish → registry.notification_fields → ActivityRecord(kind=run, run_notification=RunNotification)
  → ActivityLog.record → EmailNotifier.notify
  → render_activity → render_run (module template) | activity_email (watchers/actions)
```

- **`reconciliation.json`** feeds Excel/summary **tool text** in `conciliacion_pagos.tools`; it does **not** choose the email template.
- Template selection is **`RunNotification.module`** resolved against `notifier.email_modules` in `modules.json`.
- Watchers / per-action alerts keep **`activity_email.html`**; do not fold them into run templates.

## Two run-email modes (hard rule)

| Mode | `module` | Template | Content |
|---|---|---|---|
| **General** | `general` (default) | `templates/run_email.html` | Same visual chrome (brand, header, status pill, KPIs, cards, footer). Summary from the user **request**. Generic KPIs (actions / ok / failed). Result card from the agent answer. **No** reconciliation document cards, lote chip, or Excel download CTA. |
| **Reconciliation** | `reconciliation` | `templates/run_email_reconciliation.html` | Decision status, batch details, KPIs and document cards. Show the Excel block only when an eligible workbook is attached. Keep the footer last. |

### Selection

1. A successful tool in `notifier.reconciliation_tools` tags the action for reconciliation. Read the full configured list, including intake, decisions, status, reviewer and mirror tools. Keep this classification separate from delivery eligibility.
2. `_finish` uses `registry.notification_fields` to select the last successful process and populate `RunNotification.module` (else `default_email_module` = `general`).
3. `resolve_email_module()` uses the field; if missing/unknown, fall back to reconciliation **only** when metrics/documents/batch_id clearly look like a reconcile payload, else `general`.
4. Never hardcode "Payment Reconciler" for non-reconciliation runs.

### Registry (`modules.json` → `notifier`)

- `email_modules.<id>.template` — HTML under `config/templates/`
- `email_modules.<id>.title_key` — i18n key for process title / subject
- `email_modules.<id>.kpi_keys` — KPI tile keys for that module
- Shared `default_email_module` and payment-specific `reconciliation_module` and `reconciliation_tools`
- Theme colors, attachment suffixes (`.xlsx` only), parse patterns stay in `notifier`

New module types must be registered in `email_modules` + i18n + a template before use
(see **Framework principle** — extend the registry; never fork the notification stack).

## Decision delivery and retries

1. Trace the event through `app/backend/integrations/activity.py` → `ActivityLog.record_decision`. Validate the originating tool for the event type. Pending intake, operational decisions, test decisions and advisory reviews use different branches. Preserve `process_hash`, batch, invoices, item details, language and report digest.
2. Keep activity recording separate from sending. `EmailNotifier.notify` suppresses reconciliation summaries without `decision_status`. Successful tool tagging alone does not send mail. Check `notify_activity`, the caller's email flag and the configured recipient.
3. With a process hash, decision state and recipient, eligible notices enter the SQLite `decision_mail` queue. Preserve uniqueness by process, recipient and state. Suppress stale pending notices after confirmation begins and obsolete notices after a terminal outcome. Use `deliver_next` to retry saved payloads and recover expired leases. Never repeat the business action to resend mail.
4. Treat `pending` and `confirming` as waiting for approval. Only an `approved` event with a report and no advisory flag supplies files through `record_decision`. Keep rejected and advisory notices free of release attachments. Preserve report hash verification and distinguish mirror status from the vote.

## Content rules

- **i18n**: every user-facing string through `tr` / `tr_language` and `config/i18n.json` (en + es, same placeholders). No Spanish/English literals in notifier/agent for email copy.
- **Attachment CTA**: only on the **reconciliation** template, and only for attachable `.xlsx` via `attachment_suffixes` / `attachable_files`. Nested file rows must be **divs inside one `<td>`** (never `<tr>` inside a cell) so the adjuntos note and footer are not hoisted.
- **Footer**: always last inside the card — after result (general) or after documents + download (reconciliation). Shared footer shows request excerpt, actions, history; brand note sits below the card.
- **Header meta**: lote chip only when `batch_id` is set; do not leave a stray bullet when the chip is empty.
- **No hardcoding**: paths, tool names, KPI keys, theme, limits → `modules.json` / templates / i18n (coding skill 2b).
- **Templates are Python `str.format`**, not Jinja: placeholders are `{name}` (single braces). Do not convert them to `{{ name }}` — that breaks `notifier.py`. IDE red squiggles on those tokens inside `style="..."` are CSS validation false positives; the repo sets `html.validate.styles` / `html.validate.scripts` to `false` in `.vscode/settings.json`.
- **`modules.json` vs `reports/reconciliation.json`**: keep them separate. `notifier.*` / `email_modules` / `email_theme` live in `modules.json` (email chrome, parse patterns, module registry). `reports/reconciliation.json` is Excel/tool copy consumed by `conciliacion_pagos.tools` only. Shared metric names (`matched`, `review`, …) are a pipeline contract (emit → parse), not duplicate config to merge.

## Tests (mandatory with any change)

Run `app/tests/unit/processes/`, `app/tests/unit/integrations/test_scheduler.py` and `app/tests/unit/integrations/test_notifier.py`. Check the following behavior.

1. General run → general title/summary from request, **not** Conciliador / document / Excel CTA.
2. Reconciliation run → Conciliador mockup, KPIs, document cards, Excel download, footer after download.
3. `resolve_email_module` / explicit `module` selects the right template.
4. Attachment note order: CTA before adjuntos note before footer `Solicitud`.
5. Cover suppressed summaries, pending and confirming transitions, rejection, advisory decisions, approved workbook integrity and missing files.
6. Run `app/tests/unit/server/test_cloud_runtime.py` for decision persistence, duplicate suppression and retry behavior. Check agent tagging in `app/tests/unit/processors/test_action_tracking.py`. Use fake delivery and temporary activity storage.

## Related

- `autopilot-coding` — no hardcoding, i18n, config resources.
- `autopilot-core` — activity delivery policy and MCP reconciliation tools.

## Use-case parameters

Keep the email registry in shared configuration. Payment parsing, classification and card rules live in `app/config/use_cases/conciliacion_pagos/modules.json`. The registry maps email IDs to package names. Pass the package through rendering and delivery for per-case subject limits, branding and SMTP timeouts.

For each run, resolve the registered package before formatting the title, excerpt, theme and subject. Use the same package for attachment filtering and SMTP delivery. A case may lower the attachment size limit. The shared ceiling still applies.

### Regression checks for case-specific email

- Merge individual `notifier.email_theme` colors across all configuration layers. Test a partial palette through HTML rendering and verify that shared colors remain intact.
- Use the selected `brand_name` for the SMTP display name and HTML branding. Preserve the configured SMTP mailbox and check the parsed MIME header with Unicode and punctuation.
- Keep decision-to-style mappings in the case renderer and its configuration. Supply `EmailContent.pill_state` when a decision needs a specific status style. The shared notifier falls back to the run state.
- Suppress advisory attachments both when creating a decision and when rendering a saved payload. Test an approved advisory with an actual file path and verify that no attachment or download link appears.
