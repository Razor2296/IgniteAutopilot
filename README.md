# Ignite Autopilot

Ignite Autopilot is a Windows agent that coordinates tools across files, email, databases and Office. In payment reconciliation, the agent selects tools and explains results, dbt rules determine matches, and operators review sensitive actions. Activity emails are optional.

## Quick start for judges

**Model correction (December 27, 2026).** The Devpost entry describes an earlier Claude default. On December 13, [commit 6adbe2d](https://github.com/Razor2296/IgniteAutopilot/commit/6adbe2d2f8ef188ce7d861ac61172c44a7014fa3) changed the default to **Gemini 3.8 Flash**. Anthropic is paused in the [shipped model list](app/config/autopilot.env). The agent supports multiple providers.

| What to evaluate | What you need |
|---|---|
| [Recorded walkthrough](https://www.youtube.com/watch?v=YYG-6LBhfU0) | Browser only |
| Synthetic invoice matching and Excel output | Windows, Python 3.11 x64 and the demo dependencies below. No accounts, Azure login, model key or Excel installation required. |
| Desktop chat and local tools | Windows and your own supported model key. Model requests use your provider account and may incur charges. |
| Live document intake, persistent history and publication | Separate Ignite API, source, database and delivery credentials for the services used. A model key alone does not grant access to hosted workflows. |

### Reproduce a payment match without credentials

From a fresh checkout in Windows PowerShell, use an isolated environment outside OneDrive. Downloading dependencies requires internet access.

```powershell
$demo = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot\review-venv'
py -3.11 -m venv $demo
$python = Join-Path $demo 'Scripts\python.exe'
& $python -m pip install -r requirements.txt pgserver==0.1.4
.\scripts\Invoke-ReconciliationDemo.ps1 -Python $python
```

The [demo](scripts/Invoke-ReconciliationDemo.ps1) runs the [existing reconciliation test](app/tests/unit/mcp_servers/test_documents.py) with synthetic extraction responses. It runs the project's dbt SQL in a temporary local PostgreSQL database and writes a real workbook. It simulates document extraction and approval, with no live AI request, payment, email or Azure SQL publication.

Open the workbook at the printed path in your temporary folder. On **Matched**, look for invoice `F001-123` and its score. The PEN 150 invoice plus PEN 27 tax matches one PEN 177 bank withdrawal. Expect one match and zero pending invoices. The script stops its database and removes the temporary cluster. To use your own PostgreSQL 16 binaries instead of the optional `pgserver` package, pass `-PgBin 'C:\Program Files\PostgreSQL\16\bin'`.

### Bring your own key for desktop chat

Use a fresh Windows user profile or review your existing configuration first. From the repository root, run this before starting Autopilot. The commands preserve an existing settings file.

```powershell
$folder = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot'
New-Item -ItemType Directory -Force -Path $folder | Out-Null
$settings = Join-Path $folder '.env'
if (!(Test-Path -LiteralPath $settings)) { Copy-Item -LiteralPath .env.example -Destination $settings }
notepad.exe $settings
```

Fill in `GEMINI_API_KEY` locally, save and close the editor. Keep the file private. The [example](.env.example) selects local mode, disables Key Vault lookup and turns off scheduled reconciliation, cloud memory and activity emails. It does not sandbox desktop tools. Use synthetic files only. Restart the **engine** if it was already running, then [launch from source](#run-it-from-source) or use the installed app. Try asking “What is 150 plus 27? Answer without using tools.”

If the setup card appears, check the key name, the selected model and your provider's model access. A successful setup check confirms that a key is present. Only a live reply confirms provider access.

Everything it can touch goes through **MCP**. The window looks like **Codex** and behaves like **WhatsApp** (voice notes, read-aloud replies, call mode), keeping the essence of Ignite Chat.

Attach **files or folders** with the composer's "+" (Archivos / Carpeta), by **dragging** them onto the window or by **pasting** (Ctrl+V, including screenshots). Attaching gives Autopilot access to that path, even outside your workspace folders; screenshots and other pasted bytes are kept in `%LOCALAPPDATA%\IgniteAutopilot\uploads`.

## Install it

Download `IgniteAutopilot_Setup.exe` from the **installer-latest** pre-release of this repository (rebuilt on every PR) and run it: per-user install (no admin) in `%LOCALAPPDATA%\Programs\Ignite Autopilot`, optional desktop icon and **engine autostart with Windows** (watchers and notifications run in the background, no window). Your data in `%LOCALAPPDATA%\IgniteAutopilot` survives reinstalls. Build it locally with `.\packaging\build_installer.ps1` (needs Inno Setup 6).

**Language:** the installer asks for **English** or **Spanish** and the app uses that language everywhere (window, messages, emails, the agent's replies and the read-aloud voice). Switch it any time in **Customize → Language**.

**On a new PC**, [use your own key](#bring-your-own-key-for-desktop-chat) or, for authorized team members, follow the Azure CLI sign-in prompts to access the team vault.

## Run it from source

```powershell
.\run_autopilot.bat
```

The launcher starts the local engine (`127.0.0.1:8765`, token-protected) in the background if it is not running, then opens the window. The engine keeps watching and notifying when the window is closed.

Install Python 3.11 x64 at `%LOCALAPPDATA%\Programs\Python\Python311` on Windows. Microsoft 365 desktop is needed for `export_pdf`. On first run the launcher creates `%LOCALAPPDATA%\IgniteAutopilot\venv` outside OneDrive and installs `requirements.txt`. Azure CLI is optional when using your own model key.

## How it works

```
app/
  desktop/                    launcher.py (pywebview window + bridge; the engine token never reaches the page),
                              autopilot.py (entry of the installed exe), icon.ico
  config/                     autopilot.env (non-secret settings), mcp_servers.json (connectors + watches)
  frontend/                   Codex layout, WhatsApp UX (index.html, css/, js/, assets/, vendor/)
  server/main.py              FastAPI engine (python -m server.main)
  backend/
    core/                     runtime paths and commands, module_config, settings, logging, i18n, schemas, policy, setup_check
    processors/               agent, brains, runs, attachments, voice
    tools/                    MCP host, gateway and uploads, memory, guardrails
    integrations/             activity, notifier, watchers, scheduler, ignite_rows
    processes/                contracts.py and registry.py (shared across use cases)
      conciliacion_pagos/     handler.py, schemas.py, settings.py, email.py, gateway.py
  mcp_servers/
    shared/                   logging, path confinement, backups, DPAPI token store
    core/                     workspace, system, email, memory
    media/                    spotify, apple_music
    apps/                     steam (+ QR sign-in), whatsapp, zoom
    business/                 Office, databases, shared document tools and the MCP entry point
      conciliacion_pagos/     payment tools, inbox, matching, storage, review and publication
  dbt_objects/                reconciliation as code (ERP base, dbt models for SQL Server and Neon, procedures)
  tests/unit/                 core, processors, server, tools, integrations, processes, mcp_servers, frontend, dbt_objects
scripts/Set-AutopilotSecret.ps1   store a secret in Key Vault without exposing it
```

### Where to change backend behavior

The [agent](app/backend/processors/agent.py) runs interactive tasks. The [scheduler](app/backend/integrations/scheduler.py) runs unattended steps after checking approval policy. Both use the [process registry](app/backend/processes/registry.py) to interpret results from registered MCP tools. Unregistered tools follow the general task path.

For payment reconciliation, [the handler](app/backend/processes/conciliacion_pagos/handler.py) reads tool results, carries references between scheduled steps and validates decision events. [Payment email content](app/backend/processes/conciliacion_pagos/email.py) goes through the shared [notifier](app/backend/integrations/notifier.py). The [activity log](app/backend/integrations/activity.py) persists decision mail and retries delivery. The [documents server](app/mcp_servers/business/documents_server.py) combines [shared document tools](app/mcp_servers/business/documents.py) with [payment tools](app/mcp_servers/business/conciliacion_pagos/tools.py) and matching rules stay in [dbt](app/dbt_objects/).

The [shared search module](app/mcp_servers/business/ignite_search.py) reads the Ignite index in a read-only transaction. Its [SQL queries](app/dbt_objects/sql/comunes/) do not require payment tables.

### Adding a use case

1. Create a package in `app/backend/processes/`. Match its dbt folder name when it has one. Export `handler` from the package initializer. The [shared contract](app/backend/processes/contracts.py) requires a unique `MODULE_ID`, qualified `TOOLS` and `interpret(text, arguments)` returning action and event fields.
2. Register the package once in [USE_CASES](app/backend/processes/registry.py). A handler alone can use ordinary task summaries. Export `email` for custom mail or `gateway` for saved tasks and routes. Add scheduling, reviewer and decision hooks only when needed.
3. Place case-specific MCP tools in `app/mcp_servers/business/<package>/`. Register document tools on `documents.server` and import their module in the existing server entry point. Add the module to `INBOX_PROCESSES` only when it handles the mixed inbox. Use `documents.register_postprocessor(kind, callback)` for case-specific enrichment of both cached and fresh extractions.
4. Mirror the package in [process tests](app/tests/unit/processes/). The [agent test](app/tests/unit/processors/test_action_tracking.py) exercises a second handler alongside payments.

The payment package keeps [settings](app/backend/processes/conciliacion_pagos/settings.py), [notification fields](app/backend/processes/conciliacion_pagos/schemas.py) and [saved approvals](app/backend/processes/conciliacion_pagos/gateway.py) together. Its [prompt](app/config/prompts/conciliacion_pagos/agent.md) is inserted into the common agent instructions. Existing environment names and saved task references remain valid. The approval reason limit now uses `agent.max_decision_reason_chars` in [modules.json](app/config/modules.json). [Override aliases](app/config/module_aliases.json) preserve the previous key when the new one is absent.

### Configure a use case

Start with [shared defaults](app/config/modules.json). Give each process package a matching `app/config/use_cases/<package>/modules.json` file. Use `{}` to inherit everything. The [payment configuration](app/config/use_cases/conciliacion_pagos/modules.json) contains the payment-specific parameters.

The loader applies these files in order. Later values replace an entire key, including a list or object. The exception is `notifier.email_theme`, which inherits individual colors. Override only the colors you need. Use existing color names and nonempty strings. Invalid machine entries are ignored and invalid versioned overrides fail validation.

1. `app/config/modules.json`
2. `app/config/use_cases/<package>/modules.json`
3. `<data>/modules.json` for existing machine settings
4. `<data>/use_cases/<package>/modules.json` for machine settings specific to one case

Machine files may override known keys with the same JSON type. Restart the application after editing. To change only payment mail on one machine, put the following in `<data>/use_cases/conciliacion_pagos/modules.json`.

```json
{"notifier": {"subject_max_chars": 120, "smtp_timeout_seconds": 45}}
```

Shared code reads a case setting with `module_value("notifier", "subject_max_chars", use_case=package_name)`. Omit `use_case` for global settings. The email engine resolves the package from the registered module ID for each message. Title and request lengths, subject length, branding, theme and SMTP timeout follow that selection. The configured `brand_name` appears in the email and the sender display name. The SMTP account stays unchanged. Each renderer can set `EmailContent.pill_state` to select a shared status style. The case can lower the attachment size limit. The shared maximum always applies. Shared security rules, routing and deployment roles remain global.


### Model selection

The model is chosen in the composer (Codex-style picker). Each provider translates the shared thread history:

| Provider | Models | Key (Key Vault) |
|---|---|---|
| Anthropic | Paused: Claude Sonnet 5.5, Opus 5.5, Fable 5.1, Haiku 5.5 | `ANTHROPIC-API-KEY` |
| Azure OpenAI | GPT-4.1 Mini (GPT-6.1 Terra and Sol pending quota; Sol goes through the Responses API) | `AZURE-OPENAI-API-KEY`, `AZURE-OPENAI-ENDPOINT` |
| Google Gemini | Gemini 4 Argon, Gemini 3.8 Flash (default) | `GEMINI-API-KEY` |
| xAI Grok | Grok 4.7, Grok 4.6 | `GROK-API-KEY` |
| Perplexity Orchestrator | Auto, GLM 5.3 Flash | `PERPLEXITY-API-KEY` |
| DeepSeek | DeepSeek V4.1 Flash, DeepSeek V4 Pro | `DEEPSEEK-API-KEY` |

See the [shared documentation](docs/README.md) and the [payment reconciliation guide](docs/use_cases/conciliacion_pagos/README.md).

## What is connected

| Connector | What it does | Asks first |
|---|---|---|
| Files and code (`workspace`) | list, read, search, edit (with backups), run commands | commands and deletes |
| This PC (`system`) | health, processes, Win32 + Store apps, open apps | killing processes |
| Gmail (`email`) | read the inbox, notify you, send emails | emails to others |
| Memory (`memory`) | remember, recall, index documents in Neon | — |
| Microsoft 365 (`office`) | read/create Excel, Word, PowerPoint (backups), read PDFs, export to PDF, open in Office | — |
| Databases (`databases`) | local SQL Server (Windows auth), Neon, SQLite files; read-only queries; start SQL Server (UAC) | `execute` (writes) |
| Documents (`documents`) | Ignite API extraction, payment reconciliation (Excel report), contracts registry and expiry alerts, image analysis | — |
| Spotify (`spotify`) | your taste, search, playlists (create/add), playback | removing songs |
| Apple Music (`apple_music`) | search, library playlists, open in the Apple Music app | removing songs |
| Steam (`steam`) | library, store search, recommendations, real wishlist and cart (QR sign-in), launch games, price alerts | removing from wishlist, checkout / buying |
| WhatsApp (`whatsapp`) | open Desktop, draft a chat (you still tap Send) | drafting chats |
| Zoom (`zoom`) | open Workplace, join by meeting id or URL | joining meetings |

Approval policy: reads and reversible writes run on their own; destructive and external actions (deleting, commands, database writes, emails to others, payments) show a friendly approval card. "Approve for me" in the composer runs them without asking, for that task only. Paying is never automatic.

## What it does on its own

| Watcher | Every | What happens |
|---|---|---|
| Payment flow | Six configured windows per day | new Gmail messages with attachments: spam, no attachment, non-payment, corrupt and infected files (Microsoft Defender) are rejected; the rest is extracted with Ignite API, documents Ignite Chat processed through Ignite API are picked up from its RAG, and everything is reconciled against your registered sources (Excel, folder, or a SQL Server / Neon / SQLite table or view): extracted invoices are confirmed against the invoices in your system and every invoice is matched with the bank movement that paid it. All of it lands in the shared Neon schema `ignite_flow`. The sample accounts-payable ERP, its report objects, tests and stored procedures are a dbt project in `app/dbt_objects/` (SQL Server + Neon) |
| Documents inbox | 15 min | files dropped in `~/Documents/Autopilot/Entrada` are classified, extracted with Ignite API (invoices, receipts, bank statements, contracts, IDs, bills of lading, images), contracts registered, and invoices reconciled against payments into `~/Documents/Autopilot/Reportes/Conciliacion_*.xlsx` |
| Contract expiries | 12 h | alerts 30, 7 and 1 day before a contract ends or its notice deadline |
| Steam deals | 6 h | games on your wishlist that drop in price or reach your target |
| Ignite API | Off by default | Set `AUTOPILOT_IGNITE_WATCH_ENABLED=true` for live extraction alerts. Polling Neon every two minutes keeps compute awake. |
| Folders | 1 min | new or changed files in Downloads |
| Health | 1 min | disk or RAM above threshold (6 h cooldown) |

## Payment reconciliation and manual reprocessing

The desktop runs reconciliation at the times in `AUTOPILOT_RECONCILE_TIMES`. Disabling live extraction
alerts leaves those runs enabled. If a scheduled reconciliation exceeds the tool deadline, the scheduler
reports the failure and stops that pass before publication. Check the original run before retrying manually.
The next scheduled slot remains enabled.

For each reconciliation stage, Autopilot prepares the input and runs
`dbt run --target neon --select int_ejecutar_conciliacion` with a request ID. The dbt project owns the ERP validation,
matching criteria, scoring and business defaults. The MCP consumes the result, writes the audit and exports Excel.
The cloud image includes dbt. On Windows the installer creates `%LOCALAPPDATA%\IgniteAutopilot\dbt-venv`
when `dbt.exe` is missing and leaves an existing environment in place. Reconciliation also accepts `dbt` on PATH.
See the [dbt project guide](app/dbt_objects/README.md).

For a manual reprocess, Autopilot keeps the invoice's existing `document_id` and replaces its current extraction
in place (SCD Type 1) when the extraction changes. dbt recalculates that invoice against eligible payments. The
successful run supersedes the previous outcome and preserves it in the audit history. See the
[single-invoice deployment and verification sequence](docs/use_cases/conciliacion_pagos/e2e-payment-flow.md#reconcile-one-existing-invoice).

## What is tracked

Every activity lands in `activity.db` (Actividad view) and in your email (`AUTOPILOT_USER_EMAIL`, sent through Gmail):

| Record | When | Fields | Email |
|---|---|---|---|
| `action` | every tool call the agent makes | task, connector, tool, risk (read/write/destructive/external), approval (automatic / approved by you / Approve for me / denied), result (done/failed/denied), duration, input and output preview, run and thread ids | at once for actions that change something, are denied or fail (`AUTOPILOT_NOTIFY_ACTIONS=changes`; `all` = every action, `none` = off) |
| `run` | every finished task | instruction, model, project, voice / Approve for me flags, the numbered list of all its actions, final answer, state | always (`AUTOPILOT_NOTIFY_ACTIVITY`); also remembered in Neon |
| `watcher` | every watcher event above | what was seen or done | **on demand** (ask "send me today's alerts" → `send_activity_report`); `AUTOPILOT_NOTIFY_WATCHERS=true` would email them automatically; also remembered in Neon |

Long-term memory lives in Neon project **`ignite-rag`** (AWS US East 1), schema `autopilot`, table `memories` (runs and watcher events with 768-d Gemini embeddings). Browse it at [console.neon.tech](https://console.neon.tech) → ignite-rag → Tables → schema `autopilot`. The same project holds Ignite Chat (`chat`) and Ignite API (`ignite`).

## Secrets and setup

[Settings](app/backend/core/settings.py) resolve process environment variables first, then the user data directory's `.env`, the repository's `.env` and finally the bundled defaults. Missing secrets fall back to Azure Key Vault unless `AUTOPILOT_DISABLE_VAULT=1`. The table below describes the team deployment only. Authorized maintainers can rotate secrets in `kvigniteautopilot` with these commands.

```powershell
.\scripts\Set-AutopilotSecret.ps1 -Name AUTOPILOT-SMTP-PASSWORD
.\scripts\Set-AutopilotSecret.ps1 -Name APPLE-MUSIC-PRIVATE-KEY -FromFile "$HOME\Downloads\AuthKey_XXXXXXXXXX.p8"
```

| Item | Status |
|---|---|
| Models (Anthropic, Azure OpenAI, Gemini, Grok, DeepSeek), Neon, Ignite API key | configured |
| Gmail (`AUTOPILOT-SMTP-PASSWORD`, app password of julcuray@gmail.com) | configured |
| Spotify (`SPOTIFY-CLIENT-ID`), Steam (`STEAM-API-KEY`; account from the Steam client; wishlist/cart via QR sign-in in the Steam app) | configured |
| Apple Music (`APPLE-MUSIC-TEAM-ID`, `APPLE-MUSIC-KEY-ID`, `APPLE-MUSIC-PRIVATE-KEY` from a MusicKit key; needs the Apple Developer Program) | pending |
| Ignite API notifications (`RAG_PERSIST_ENABLED=true` in Ignite API, after its freeze on 2026-11-16) | pending |

OAuth tokens (Spotify, Apple Music, Steam) are stored per user with Windows DPAPI in the data dir.

## Cloud node (Azure and Google)

Merging changes to the cloud engine or its deployment inputs into `main` builds the Linux image (`Dockerfile`) and deploys the **headless engine** to Azure Container Apps (`ignite-autopilot`, same environment as Ignite API) and Google Cloud Run (`ignite-autopilot`, project `ignite-502301`, europe-west1). In the cloud it runs the agent loop with every model and the Linux connectors (Gmail, memory, documents through Ignite API), protected by the engine token (`AUTOPILOT-ENGINE-TOKEN`); the window and the Windows connectors stay on the PC.

**Remote mode** (default, `AUTOPILOT_RUNTIME_MODE=remote` in `app/config/autopilot.env`): the installer stays light and the payment-flow intake runs on the Azure Container App (Gmail, ClamAV, Ignite API extraction into Neon). ACA scales 0–1 to keep POC cost low; the desktop's six scheduled reconciliation windows (`AUTOPILOT_RECONCILE_TIMES`: 03:00, 08:00, 12:00, 16:00, 19:00 and 00:00 PC time) wake it for intake. The desktop reaches it as the MCP server `payments` (`app/config/mcp_servers.remote.json` → `/mcp/documents`) and also supports on-demand reconciliation. Set `AUTOPILOT_RUNTIME_MODE=local` in the user `.env` to run everything on the PC. Details and the one-time setup (`scripts/Setup-CloudDeploy.ps1`) are in [.github/CI.md](.github/CI.md).

The cloud node exposes `start_task`, `upload_file`, `reconciliation_status`, `list_tasks`, `get_task`, `decide_task` and `cancel_task` at `/mcp/agent`. External tasks cannot enable automatic approval.

### Reconciliation approvals

The Windows installer includes the MCP client for IDEs. The optional owner setup stores a personal credential in Windows Credential Manager. Open **Autopilot MCP - IDE settings** in Start for the generated Codex, Cursor and VS Code profiles. See [MCP setup and owner enrollment](docs/shared/owner-approvals-provisioning.md#3-mcp-clients-no-literals).

The desktop and MCP share a proposal in Neon. Two different people at the same approval level must approve it. The first vote keeps the workbook private and rotates the call ID. The second reviewer reloads the proposal and confirms it. A rejection closes an open proposal immediately. A timeout or cancellation leaves it pending. See [deployment and enrollment](docs/shared/owner-approvals-provisioning.md#deployment-and-enrollment) before upgrading.

For Ignite Chat, read `pending_calls` from `get_task` and show the exact action to the owner. Only after the owner confirms, send `decide_task` with the matching `run_id`, `call_id`, a JSON boolean `approved` and a `reason` for saved proposals. For a live call, poll for the result. Acknowledging the decision alone does not confirm publication. Denying a proposed release rejects the proposal. Denying an unrelated tool skips it.

Agent sessions and event cursors are in memory. After a restart, call `list_tasks` with `include_saved` set to true, or fetch a specific test with `reconciliation_status`. Confirm the correct proposal by date and invoices, then use its saved `pending_decision` pair. Never replay an arbitrary tool or automatically select the latest proposal. Neon stores the decision, owner alias, redacted reason and timestamp. Hosted workbooks use the private MCP staging container under `proposals/`. Keep those blobs for at least the review period. Earlier proposals without a backup require the original workbook.

### Configure remote approvers

Cursor, Ignite Chat and Autopilot share one owner-approval path. Checklist: [`docs/shared/owner-approvals-provisioning.md`](docs/shared/owner-approvals-provisioning.md). APIM policy: [`scripts/azure/apim-forward-owner-token.policy.xml`](scripts/azure/apim-forward-owner-token.policy.xml). Client MCP examples: [`.cursor/mcp.json`](.cursor/mcp.json) and [`docs/mcp-clients/cursor-ignite-chat.mcp.example.json`](docs/mcp-clients/cursor-ignite-chat.mcp.example.json) (env refs only).

1. Generate a distinct, high-entropy random credential for each reviewer in a secure credential manager. Use at least 32 random bytes encoded as hex. Keep the actual credential out of chat, prompts, tool arguments and logs.
2. Store a JSON object mapping each pseudonymous owner alias to the lowercase SHA-256 hex digest of the exact credential text. Use `scripts/Set-AutopilotSecret.ps1 -Name AUTOPILOT-APPROVAL-OWNERS` with the hidden prompt. Preserve existing entries when adding owners. Use letters, digits, underscores or hyphens for aliases, up to 48 characters.
3. Deploy or refresh the Azure Container App so it loads the Key Vault reference. Other hosted runtimes must provide the same JSON in `AUTOPILOT_APPROVAL_OWNERS`. Restart after revoking or rotating an owner.
4. Configure the trusted client to attach `X-Autopilot-Owner-Token` for the signed-in reviewer alongside the engine authentication header. Forward it through APIM over HTTPS and exclude both credentials from diagnostics. Never share one owner credential among users. The client must obtain explicit user confirmation of each decision. A credential identifies the caller, not a physical button press.

Without a valid independent owner credential, hosted decisions fail closed. The local desktop continues to use its local engine authentication.

Hosted same-chat proof of concept: the Cursor HTTP connection keeps one session owner token. After that token is accepted, `decide_task` with `reviewer` records the vote as that provisioned alias, so Julian and Razor can both approve from the same cloud chat. Local MCP still selects the named reviewer's saved credential. APIM keeps forwarding the existing owner header; no APIM configuration change is required. See [hosted same-chat dual approval](docs/shared/owner-approvals-provisioning.md#hosted-same-chat-dual-approval-proof-of-concept).

## Data on this PC

`%LOCALAPPDATA%\IgniteAutopilot`: `activity.db`, threads, logs, `backups/` (every file Autopilot overwrites), voice notes, `uploads/` (pasted or dropped bytes) and `attachment_grants.json` (paths you attached), `documents/` (extraction ledger, contracts registry), Steam wishlist tracking, encrypted tokens, engine token, venv.

## Repository layout

| Folder | What it holds |
| --- | --- |
| `app/` | the product, folders only: `backend/`, `server/` (engine), `mcp_servers/`, `desktop/` (window + exe entry), `frontend/`, `config/`, `dbt_objects/`, `tests/unit/<layer>/` |
| `app/dbt_objects/` | business use cases as code (dbt project `ignite_dbt`), one folder per use case in `models/`, `macros/`, `seeds/`, `tests/` and `sql/` (shared macros in `macros/comunes`); first use case `conciliacion_pagos`: ERP base SQL, models for SQL Server (`erp`) and Neon (`neon`), keys and stored procedures |
| `packaging/` | Windows installer (PyInstaller + Inno Setup) |
| `scripts/` | Key Vault secrets, cloud setup, CI helpers |
| `functions/` | Independently deployed Azure Functions projects (currently Gmail payment ingestion) |
| `.github/` | CI, installer and deploy workflows |
| `.agents/skills/` | project skills |

The Gmail → Blob → Event Grid → Function → Ignite API → Neon POC runbook, synthetic files and stage-timing SQL are in
[`docs/use_cases/conciliacion_pagos/e2e-payment-flow.md`](docs/use_cases/conciliacion_pagos/e2e-payment-flow.md).

Virtual environments, installer builds, caches and test logs never live in this folder (OneDrive syncs it); they go to `%LOCALAPPDATA%\IgniteAutopilot` or are ignored by git.

## Tests

```powershell
$py = "$env:LOCALAPPDATA\IgniteAutopilot\venv\Scripts\python.exe"
& $py -m pytest
& $py -m ruff check app
```

The suite enforces the project rules (logger and docstrings everywhere, no `print`, documented constants, no console windows from subprocesses) and covers the policy, the agent loop, every brain, every MCP server, the repository layout and the dbt project without network.

Project skills: `.agents/skills/autopilot-core` (architecture and product decisions) and `.agents/skills/autopilot-coding` (coding rules). All work goes on the `Develop` branch.
