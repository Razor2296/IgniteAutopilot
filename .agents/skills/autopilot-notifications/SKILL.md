---
name: autopilot-notifications
description: >-
  Ignite Autopilot run-email notification rules: general vs reconciliation
  templates, RunNotification.module, email_modules registry in modules.json,
  i18n labels, Excel-only attachment CTA, footer placement. Use when changing
  notifier.py, run_email*.html, activity_email.html, RunNotification, agent
  finish/email tagging, modules.json notifier section, i18n run_email_* keys,
  or notification tests.
---

# Skill: Run-email notifications (Ignite Autopilot)

Do **not** change the notification system without following these rules. They keep
every Autopilot run email on the shared mockup chrome while separating business
content by module.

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
| **Reconciliation** | `reconciliation` | `templates/run_email_reconciliation.html` | Title **Conciliador de Pagos** / Payment reconciler, lote chip + date, reconciliation KPIs, document cards (incl. unidentified payments), downloadable Excel attachment block, then footer. |

### Selection

1. Agent tags `email_module=reconciliation` only when a tool in `notifier.reconciliation_tools` succeeds (`documents__reconcile_payments`, `documents__reconcile_flow`).
2. `_finish` copies that into `RunNotification.module` (else `default_email_module` = `general`).
3. `resolve_email_module()` uses the field; if missing/unknown, fall back to reconciliation **only** when metrics/documents/batch_id clearly look like a reconcile payload, else `general`.
4. Never hardcode "Conciliador de Pagos" for non-reconciliation runs.

### Registry (`modules.json` → `notifier`)

- `email_modules.<id>.template` — HTML under `config/templates/`
- `email_modules.<id>.title_key` — i18n key for process title / subject
- `email_modules.<id>.kpi_keys` — KPI tile keys for that module
- `default_email_module`, `reconciliation_module`, `reconciliation_tools`
- Theme colors, attachment suffixes (`.xlsx` only), parse patterns stay in `notifier`

New module types must be registered in `email_modules` + i18n + a template before use.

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
5. Existing tests must not assume Conciliador for every run.

## Related

- `autopilot-coding` — no hardcoding, i18n, config resources.
- `autopilot-core` — activity emailed, MCP documents reconcile tools.
