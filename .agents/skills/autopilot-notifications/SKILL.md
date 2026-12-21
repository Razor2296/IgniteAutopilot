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
operational process**. Conciliación de Pagos is only the first use case; the next
planned case is **gestión de proyectos** (its own dbt folder, database/schema, report
texts, and email module).

When a new operational case arrives:

1. **Keep the architecture as-is** — do not invent a parallel notification pattern,
   a second notifier, a new activity kind for “business emails”, or a restructured
   `config/` / `dbt_objects/` layout.
2. **Extend by registration** — add the case to the same `notifier.email_modules`
   registry (`modules.json`): `template`, `title_key`, `kpi_keys`, plus tool-name
   tags that set `RunNotification.module`.
3. **Add only case data** — new HTML under `config/templates/`, en/es keys in
   `i18n.json`, optional `config/reports/<caso>.json` for Excel/tool copy, and (for
   data) one new folder per use case under `dbt_objects/` (same rule as coding/core).
4. **Reuse chrome** — shared brand/header/KPI/card/footer mockup; case-specific
   blocks stay inside that shell (as reconciliation does today vs `general`).

Example: gestión de proyectos → `email_modules.project_management` (or similar id),
`templates/run_email_project_management.html`, i18n title/KPI/result keys, and
`reports/project_management.json` if it emits a workbook — **not** a new email
subsystem.

## Architecture (do not bypass)

```
agent._finish → ActivityRecord(kind=run, run_notification=RunNotification)
  → ActivityLog.record → EmailNotifier.notify
  → render_activity → render_run (module template) | activity_email (watchers/actions)
```

- **`reconciliation.json`** feeds Excel/summary **tool text** in `documents_server`; it does **not** choose the email template.
- Template selection is **`RunNotification.module`** resolved against `notifier.email_modules` in `modules.json`.
- Watchers / per-action alerts keep **`activity_email.html`**; do not fold them into run templates.

## Two run-email modes (hard rule)

| Mode | `module` | Template | Content |
|---|---|---|---|
| **General** | `general` (default) | `templates/run_email.html` | Same visual chrome (brand, header, status pill, KPIs, cards, footer). Summary from the user **request**. Generic KPIs (actions / ok / failed). Result card from the agent answer. **No** reconciliation document cards, lote chip, or Excel download CTA. |
| **Reconciliation** | `reconciliation` | `templates/run_email_reconciliation.html` | Decision status, batch details, KPIs and document cards. Show the Excel block only when an eligible workbook is attached. Keep the footer last. |

### Selection

1. A successful tool in `notifier.reconciliation_tools` tags the action for reconciliation. Read the full configured list, including intake, decisions, status, reviewer and mirror tools. Keep this classification separate from delivery eligibility.
2. `_finish` copies that into `RunNotification.module` (else `default_email_module` = `general`).
3. `resolve_email_module()` uses the field; if missing/unknown, fall back to reconciliation **only** when metrics/documents/batch_id clearly look like a reconcile payload, else `general`.
4. Never hardcode "Conciliador de Pagos" for non-reconciliation runs.

### Registry (`modules.json` → `notifier`)

- `email_modules.<id>.template` — HTML under `config/templates/`
- `email_modules.<id>.title_key` — i18n key for process title / subject
- `email_modules.<id>.kpi_keys` — KPI tile keys for that module
- `default_email_module`, `reconciliation_module`, `reconciliation_tools`
- Theme colors, attachment suffixes (`.xlsx` only), parse patterns stay in `notifier`

New module types must be registered in `email_modules` + i18n + a template before use
(see **Framework principle** — extend the registry; never fork the notification stack).

## Decision delivery and retries

1. Trace the event through `app/backend/core/activity.py` → `ActivityLog.record_decision`. Validate the originating tool for the event type. Pending intake, operational decisions, test decisions and advisory reviews use different branches. Preserve `process_hash`, batch, invoices, item details, language and report digest.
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
- **`modules.json` vs `reports/reconciliation.json`**: keep them separate. `notifier.*` / `email_modules` / `email_theme` live in `modules.json` (email chrome, parse patterns, module registry). `reports/reconciliation.json` is Excel/tool copy consumed by `documents_server` only. Shared metric names (`matched`, `review`, …) are a pipeline contract (emit → parse), not duplicate config to merge.

## Tests (mandatory with any change)

In `app/tests/unit/integrations/test_notifier.py` (and agent tagging where needed):

1. General run → general title/summary from request, **not** Conciliador / document / Excel CTA.
2. Reconciliation run → Conciliador mockup, KPIs, document cards, Excel download, footer after download.
3. `resolve_email_module` / explicit `module` selects the right template.
4. Attachment note order: CTA before adjuntos note before footer `Solicitud`.
5. Cover suppressed summaries, pending and confirming transitions, rejection, advisory decisions, approved workbook integrity and missing files.
6. Run `app/tests/unit/server/test_cloud_runtime.py` for decision persistence, duplicate suppression and retry behavior. Check agent tagging in `app/tests/unit/processors/test_action_tracking.py`. Use fake delivery and temporary activity storage.

## Related

- `autopilot-coding` — no hardcoding, i18n, config resources.
- `autopilot-core` — activity delivery policy and MCP reconciliation tools.
