---
name: autopilot-core
description: "Ignite Autopilot architecture and product scope: local engine (FastAPI on 127.0.0.1 + token), MCP host for every capability, Claude agent loop, owner approval policy, Neon RAG (schema autopilot), activity log emailed, watchers (Ignite API extractions, folders, health), Codex layout with WhatsApp UX, Azure resources. Use when adding a capability, connector, watcher, UI view, or touching policy, memory, notifications or deployment."
---

# Skill: Ignite Autopilot core

## Product (owner decisions, 2026-11-01)

- Autopilot is the **agent** of the Ignite family (Ignite Chat is the assistant, frozen as POC). It does Codex-style tasks on the user's folders and code, personalized to the programs installed on the PC, and acts on its own within the approval policy.
- **Everything goes through MCP.** New capability = new MCP server (own, in `app/mcp_servers/<core|media|apps|business>/`, or external in `app/config/mcp_servers.json`). The engine never gains a hardcoded integration.
- **Every activity is tracked and emailed** (owner decision 2026-11-02): each tool call is an `action` record (connector, tool, risk, approval, result, duration, input/output preview, run/thread ids), emailed at once when it changes something, is denied or fails (`AUTOPILOT_NOTIFY_ACTIONS=changes|all|none`); each task is a `run` record listing all its actions (always emailed, remembered in Neon); watcher events are `watcher` records, **not emailed automatically** (owner decision 2026-11-04: alerts on demand, `AUTOPILOT_NOTIFY_WATCHERS=false`); the agent shows them with `email.activity_report` and emails them with `email.send_activity_report` when the user asks. Health alerts read "CPU 20% · RAM 93% · Disco C:\ 92%". All in `activity.db`.
- **Every file processed by Ignite API is emailed** (watcher on `ignite.extractions`, read-only). Requires `RAG_PERSIST_ENABLED=true` in Ignite API (pending: Ignite API is frozen until the GitLab hackathon results on 2026-11-16).

## Architecture

Layout mirrors Ignite Chat (owner decision 2026-11-02):

```
app/
  launcher.py                 pywebview window + DesktopBridge
  config/                     autopilot.env, mcp_servers.json
  frontend/                   index.html, css/, js/, assets/, vendor/
  server/main.py              FastAPI engine (python -m server.main)
  backend/
    core/                     settings, logging_setup, schemas, policy, runs, activity
    processors/               agent (tool-use loop), brains (Anthropic / Azure OpenAI / Gemini)
    tools/                    mcp_host, memory (Neon pgvector)
    integrations/             notifier (Gmail), watchers (Ignite API, folders, health)
    voice/                    voice_processor (STT + stored voice notes)
  mcp_servers/
    shared/                   common (logging, confine), secure_store (DPAPI)
    core/                     workspace, system, email, memory
    media/                    spotify, apple_music
    apps/                     steam (+ steam_session QR sign-in), whatsapp, zoom
    business/                 office, databases, documents (+ ignite_client, reconciliation, vision)
  tests/unit/                 core, processors, server, tools, integrations, voice, mcp_servers, frontend
```

- `app/launcher.py` — pywebview window + `DesktopBridge`. Starts the engine detached if `/health` fails. The engine token stays in Python (never in JS).
- `app/server/main.py` — FastAPI on `127.0.0.1:8765`; `/health` public, every `/api/*` requires `X-Autopilot-Token` (random 256-bit, `<data>/engine_token`, `hmac.compare_digest`, fails closed). Lifespan opens and closes MCP sessions in the same task.
- `app/backend/tools/mcp_host.py` — stdio + streamable HTTP (mcp SDK 2.x). Child env = allowlist (`CHILD_ENV_ALLOWLIST`) + explicit registry `env`; secrets only via `{secret:ENV_NAME}`. Tool names `<server>__<tool>`. Use `asyncio.timeout` (never `wait_for`) around session setup: anyio cancel scopes must exit in the task that entered them.
- `app/backend/processors/agent.py` — proactive by prompt (does reversible next steps itself, proposes the ones needing approval or money); provider-agnostic tool-use loop (default `AUTOPILOT_MODEL=anthropic:claude-sonnet-5-5`; the composer's model picker sends `RunRequest.model`, validated against `AUTOPILOT_MODELS`), max steps, history trim that never starts on an orphan `tool_result`, memories injected in the **system prompt** only. Voice turns append `VOICE_TURN_RULES` (short spoken answers, same contract as Ignite Chat's `VOICE_TURN_LABEL`).
- `app/backend/processors/brains.py` — threads are stored in Anthropic block format; each brain translates: **Anthropic** (SDK; foreign keys stripped), **Azure OpenAI** (Chat Completions + function calling over httpx; supports the v1 endpoint `…/openai/v1` with `model` in the body *and* the classic `/openai/deployments/<model>` + api-version; key `api-key` header), **Gemini** (generateContent + functionDeclarations with `parametersJsonSchema`, OpenAPI-subset fallback; `thoughtSignature` kept in `_gemini_signature` and echoed back; functionResponse needs the tool name). **xAI Grok** and **DeepSeek** (2026-11-02, from Ignite Chat: same endpoints `https://api.x.ai/v1` / `https://api.deepseek.com` in `AUTOPILOT_*_BASE_URL`, keys GROK-API-KEY / DEEPSEEK-API-KEY copied from kvignitechatsiu) share `CompatibleBrain` (OpenAI Chat Completions + Bearer); DeepSeek's `reasoning_content` is kept in `_reasoning` and echoed back on tool-call turns (thinking mode requires it). Verified live with a tool call on Claude Sonnet 5.5, GPT-4.1 Mini, Gemini 3.8 Flash (2026-11-01) and Grok 4.7 / 4.6, DeepSeek Flash / V4 Pro (2026-11-02).
- `app/backend/core/policy.py` — risk from MCP annotations: read-only → READ; non-destructive closed-world → WRITE; non-destructive open-world → EXTERNAL; anything else or unannotated → DESTRUCTIVE. READ/WRITE run alone; DESTRUCTIVE/EXTERNAL wait for approval unless "Aprobar por mí". Registry `risk_overrides` win. Writes must be reversible (workspace keeps backups in `<data>/backups`).
- `app/backend/tools/memory.py` — Neon pgvector `autopilot.memories` (768-d `gemini-embedding-001`, normalized). **Sync psycopg in `asyncio.to_thread`**: async psycopg cannot run on Windows' Proactor loop, which MCP stdio requires. Schema setup behind a lock. Search path `autopilot,public,extensions` (pgvector lives in `extensions`).
- `app/backend/integrations/watchers.py` — Ignite (read-only connection), folders (snapshot diff, baseline on first scan), health (thresholds + 6 h cooldown), and **MCP tool watches** declared per server in the registry (`"watch": [{"tool", "interval_seconds", "title", "description"}]`, min 300 s): only READ tools run unattended; non-empty output (not `(no output)`) becomes an emailed activity. State in `<data>/watch_state.json`.
- `app/backend/integrations/notifier.py` — Gmail SMTP/IMAP with an app password (`AUTOPILOT-SMTP-PASSWORD` in Key Vault). Missing password = warning, never a crash.
- Data dir: `%LOCALAPPDATA%\IgniteAutopilot` (threads, activity.db, logs, backups, token, optional `.env` and `mcp_servers.json` overrides).

## Own MCP servers

| Server | Tools (risk) |
|---|---|
| `workspace` | list_roots, list_dir, read_file, search_text (read); write_file, edit_file (write, backup); run_command, delete_path (destructive) |
| `system` | system_health, list_processes, installed_programs (read); open_app_or_file (write); kill_process (destructive) |
| `email` | list_inbox, read_email, activity_report (read); notify_me, send_activity_report (write, to the user only); send_email (external) |
| `memory` | recall (read); remember, index_document (write) |
| `spotify` | my_profile, top_items, recently_played, search, my_playlists, now_playing (read); connect_account, create_playlist, add_to_playlist, play, pause, next_track (write: own account, reversible); remove_from_playlist (destructive) |
| `apple_music` | my_profile, search, my_playlists, recently_played, heavy_rotation (read); connect_account, create_playlist, add_to_playlist, play, open_library (write); remove_from_playlist (destructive) |
| `steam` | connection_status, my_profile, resolve_vanity, owned_games, recently_played, search_store, game_details, recommend_games, my_wishlist, wishlist_show, wishlist_deals, show_cart (read); launch_game, open_steam, connect_account, wishlist_add, add_to_cart (write); wishlist_remove (destructive); checkout, buy_game, open_store_page, open_store_pages (external) |
| `whatsapp` | how_it_works (read); open_app (write); open_chat, draft_message (external — user still taps Send) |
| `zoom` | how_it_works (read); open_app (write); join_meeting, join_from_url (external) |
| `office` | excel_read, word_read, pptx_read, pdf_read (read); excel_write, word_create, pptx_create, export_pdf, open_in_office (write, backups) |
| `databases` | list_connections, list_databases, list_tables, describe_table, query (read: single SELECT/WITH validated + read-only session/rollback); start_sql_server (write, UAC); execute (destructive) |
| `documents` | document_types, extract_document, contracts_list, contracts_due, analyze_image (read); reconcile_payments, register_contract, process_inbox (write) |

Spotify (2026-11-01): Web API with OAuth **PKCE** (no client secret). Client ID in Key Vault `SPOTIFY-CLIENT-ID`: Spotify app "Ignite Autopilot" (created 2026-11-01, development mode, Web API, 32-hex Client ID). `/authorize` redirects to login even for unknown IDs, so validate with `probe_client` (token endpoint: `invalid_grant` = real app, `invalid_client` = wrong ID). Redirect `http://127.0.0.1:8766/callback` must be registered in the Spotify dashboard. First tool call without a token opens the browser; the one-shot loopback listener captures the code (`state` checked, 180 s timeout). Tokens are stored encrypted with **DPAPI** (`mcp_servers/shared/secure_store.py`, per-user + entropy) in `<data>/spotify_token.bin` and refreshed automatically (old refresh token kept when Spotify omits a new one). Playlist endpoints try the new `/items` and `/me/playlists` paths first and fall back to `/tracks` and `/users/{id}/playlists` on 404. Playback control needs Premium.

Apple Music (2026-11-02): MusicKit developer JWT (ES256, Team ID + Key ID + `.p8` in Key Vault `APPLE-MUSIC-*`) plus Music User Token from MusicKit on the Web. Loopback `http://127.0.0.1:8767/callback` serves the auth page and captures the token (DPAPI `<data>/apple_music_token.bin`). Library playlist create/add via Apple Music API; `play` opens `music.apple.com` so the Windows Apple Music app handles playback (no Spotify-style remote player API). Requires an active Apple Music subscription for personalized library endpoints.

Steam (2026-11-02): Web API key `STEAM-API-KEY`; the SteamID64 comes from `HKCU\Software\Valve\Steam\ActiveProcess\ActiveUser` (account id + 76561197960265728) unless `STEAM_ID` is set. Library tools need the profile's game details public. Library and recent games from `IPlayerService`; store search / appdetails unauthenticated; `recommend_games` is a genre heuristic from the most-played owned titles. Store prices use `STEAM_CC=PE` (soles). Account writes (owner decision 2026-11-02: act by default, ask only to pay) use a Steam session from the **QR sign-in** (`mcp_servers/apps/steam_session.py`: `IAuthenticationService/BeginAuthSessionViaQR` with platform SteamClient, QR rendered locally with `segno` into `<data>/steam_login.html`, approved in the Steam mobile app; refresh/access tokens in DPAPI `<data>/steam_session.bin`, renewed with `GenerateAccessTokenForApp`; never the password or browser cookies). `wishlist_add` → `IWishlistService/AddToWishlist` (+ tracking in `<data>/steam_wishlist.json` with reason and target price), `wishlist_remove` → `RemoveFromWishlist`, `add_to_cart` → `IAccountCartService/AddItemsToCart` with the app's default package; `checkout`/`buy_game` only open the cart (external). `wishlist_deals` (MCP watch, 6 h) covers tracked games and the Steam wishlist, never signs in unattended. `launch_game` uses `steam://run/<appid>`; `buy_game` only opens the store page (external) — Autopilot never completes payment. Client path is read from the Valve registry (this PC: OneDrive\\Steam).

Business (2026-11-02, owner priority: payment reconciliation, contracts, images, all autonomous):
- `office`: openpyxl / python-docx / python-pptx (works with Office closed), pypdf for `pdf_read`, `export_pdf` via Microsoft 365 COM (pywin32 `DispatchEx` = hidden separate instance, Quit in finally); paths confined, overwrite keeps a backup. The prompt forbids ad-hoc scripts / pip installs when a tool exists (they triggered three run_command approvals for a CV-to-PDF task). Microsoft 365 C2R installed (Excel, Word, PowerPoint, Access, new Outlook without COM).
- `databases`: SQL Server 2025 instance MSSQLSERVER (service Automatic but often stopped; `start_sql_server` triggers UAC), ODBC Driver 18, Windows auth, TrustServerCertificate; Neon via psycopg read-only session (schemas autopilot, chat, ignite, extensions, public); `sqlite:<path>` read-only URI. `query` = one SELECT/WITH without write keywords (comments/strings stripped) and is also enforced by the session; `execute` always needs approval.
- `documents`: Ignite API `POST /api/v1/extract` (X-API-Key = vault IGNITE-API-KEY, `mode=auto`, 202 → poll `/api/v1/jobs/{id}`), URL in the registry env. `extracted_info` = {row_N: {Field: {value}}} or a list of those → flattened rows. Templates used: Invoice_Standard, Bank_Statement, Payment_Receipt, Purchase_Order, Employment_Contract, Identity_Document, Bill_of_Lading, Medical_Prescription, Tax_Return, Resume_CV. Classification by Gemini (`AUTOPILOT_VISION_MODEL`) with file-name fallback; photos of invoices/receipts/statements fall back to Gemini with the template's field list; non-labor contracts and free images use Gemini. Ledger `<data>/documents/ledger.json` keyed by SHA-256 (never extracts twice); contracts `<data>/documents/contracts.json`. Reconciliation: invoice candidates = line sum, Subtotal, + IGV/IVA amount; score amount 50, invoice number in payment text 35, counterparty 10, date window 5 (−20 outside); ≥50 with amount = matched (≥85 high), ≥35 = review; one-to-one greedy; Excel report with Conciliados / Revisar / Facturas pendientes / Pagos sin identificar in `~/Documents/Autopilot/Reportes`. Inbox `~/Documents/Autopilot/Entrada` (Windows "Documents" is redirected to a client OneDrive folder, so it is not used). Watches: `process_inbox` every 15 min (≤5 files per pass, then reconciles), `contracts_due` every 12 h (alerts at 30/7/1 days before end or notice deadline, once each). Verified live 2026-11-02 (invoice docx → Ignite API → matched 1,770.00 high; Bill_of_Lading image; Neon schemas).
- MCP watches may run READ and WRITE tools (no approval needed); DESTRUCTIVE/EXTERNAL never run unattended.

WhatsApp / Zoom (2026-11-02): deep-link connectors for the apps installed on this PC (WhatsApp Desktop Store package, Zoom Workplace). They open or pre-fill; they do not scrape chats or create cloud meetings. Generic Win32 + Store discovery stays on `system` (`installed_programs`, `store_apps`, `open_app_or_file`).

Paths are confined to `AUTOPILOT_WORKSPACE_ROOTS` (`confine()` raises `AccessDenied`, a `ToolError` whose message reaches Claude). Servers log to stderr only (stdout is the protocol).

## UI (Codex layout, WhatsApp UX)

- Codex: left rail (Tareas, Actividad, Conectores, Vigilancia, tema, Personalizar), sidebar with Nueva tarea / Proyectos / Recientes, centered empty state "¿Qué hacemos en <proyecto>?", composer with context chips, "Aprobar por mí" toggle, model label.
- WhatsApp: palette and bubbles of Ignite Chat, tails on the first bubble of a run, ticks (sent → delivered → read/blue when the run ends), "escribiendo…" / "esperando tu aprobación…" in the header, unread badges on threads, pill composer and search.
- **Ported from Ignite Chat (2026-11-01):**
  - *Thinking phrases* in the typing bubble and header: rotating phrases chosen from the prompt topic (code, email, music, machine, folders, memory); every `tool_call` replaces them with the real action (`SERVER_PHRASES`: "Trabajando en tus archivos…", "Consultando tu Gmail…").
  - *Voice notes*: mic swaps with send (`.composer.has-content`); recording bar with live waveform, timer, discard (also Esc) and send; max 5 min. The user bubble is **only** the WhatsApp voice player (play/pause, waveform progress, 1x/1.5x/2x, duration) — **no transcript is shown** (owner decision 2026-11-01); a failed transcription removes the bubble and shows a toast. Transcription: `POST /api/transcribe` → `backend/voice/voice_processor.py` (Gemini `AUTOPILOT_STT_MODEL`, inline audio, key in header), which also stores the audio in `<data>/voice/vn_<id>.<ext>` and returns `voice_id`. The run carries `voice=true`, `voice_id`, `voice_seconds`; a reopened chat loads the audio lazily on play through `GET /api/voice/{voice_id}` (id regex-validated).
  - *Steps hidden* (owner decision 2026-11-01): tool step cards are hidden (`body:not(.show-steps) .step`); the chat shows only the model's messages and the live thinking phrase; approval cards always stay visible. "Personalizar → Pasos de herramientas" re-enables them (`prefs.showSteps`).
  - *Read aloud*: replies to voice notes are spoken with `speechSynthesis` (Spanish voice, Markdown stripped); header speaker toggle, persisted in prefs; recording or sending cancels speech.
  - *Mic = Ignite Chat behaviour*: VAD (time-domain RMS > 0.018 for 200 ms = speech; 1.8 s of silence after speech auto-sends, 1.2 s in calls); click the mic again to send now; silent captures are discarded and listening resumes; **voice loop**: after the spoken reply ends the mic reopens until the user discards (trash/Esc), types, or 12 s pass without speech; **barge-in**: while Autopilot speaks, a louder-threshold monitor reopens the mic when the user talks; max 5 min per note.
  - *Call mode*: header phone button opens a WhatsApp call overlay (pulsing avatar, status Escuchando/Pensando/Hablando, timer, live wave, mute, hang up/Esc); loop and read-aloud are forced on; messages keep landing in the chat behind.
- *Provider logos + user photo* (Ignite Chat assets `frontend/assets/<provider>-color.svg`): threads store `model` (`provider:model`); the chat header and the Recientes rows show that provider's logo, the picker shows logos on every option and on the button. No avatars beside bubbles (WhatsApp 1:1 rule). The user's photo (Personalizar → Tu foto; center-cropped 256 px JPEG in `localStorage['autopilot.avatar']`, never sent to the engine or model) replaces the rail initial.
- *Model picker*: Codex-style "Model ▾" menu grouped by provider (Anthropic / OpenAI (Azure) / Google Gemini / xAI Grok / DeepSeek, logos from Ignite Chat assets), choice persisted in prefs.
- *Welcome + window fit* (2026-11-04): an empty task shows a welcome bubble (greeting by time of day and name, what Autopilot can do — `WELCOME_CAPABILITIES` filtered by connected servers — and the project question); like Ignite Chat it is display-only, never stored nor sent to the model. The window opens centered at 1320×840 or 90% of the screen when smaller (`launcher.window_geometry`); `.view`/`.messages` have `min-height: 0` and `.composer-wrap` `flex-shrink: 0` so the composer is always visible; short screens compact the logo. Send buttons use the horizontal filled WhatsApp arrow (`svg.send-icon`).
- Tool calls render as step cards (server · tool, status chip, collapsible input/output). Approvals are friendly amber cards (2026-11-03): plain-Spanish action (`ACTION_LABELS`, else the tool description), connector title + risk note, labelled arguments from the structured `arguments` of `approval_required` (commands/SQL as real code, paths as folder name + full path), raw JSON only under "Detalles técnicos"; once decided they collapse to one line "✔ Aprobado / ✖ Rechazado" (click to expand).
- Security: model text only via `renderMarkdown()` (DOMPurify), everything else via `textContent`/`escapeHtml`; links open through `open_external` (http/https only); never `innerHTML +=` on a container.

## Windows installer (2026-11-04, same mechanism as Ignite Chat)

- One PyInstaller onedir executable `Ignite Autopilot.exe` (entry `app/autopilot.py`): no flag = window, `--engine` = engine, `--run-module <module>` = an MCP server (only `mcp_servers.*` / `server.*`). `backend/core/runtime.py` builds the commands: `engine_command()` for the launcher, `frozen_args()` rewrites registry `{python} -m <module>` to `--run-module` inside the exe, so `mcp_servers.json` is unchanged.
- `packaging/build_installer.ps1` builds in `%TEMP%` (outside OneDrive), with `PYTHONPATH=app` (`--collect-submodules` ignores `--paths`; without it `server`/`mcp_servers` were silently left out and the exe died with 'No module named server'), checks `PYZ-00.toc` for `server.main`/servers/`launcher`, then Inno Setup `packaging/IgniteAutopilot.iss` → `release/IgniteAutopilot_Setup.exe`. Do not `--collect-all mcp` (pulls the CLI, needs typer).
- Installer: per-user `{localappdata}\Programs\Ignite Autopilot`, no admin, optional desktop icon, optional autostart (HKCU Run `IgniteAutopilotEngine` = `"Ignite Autopilot.exe" --engine`), stops the running engine before upgrading/uninstalling, WebView2 check, never ships `.env`.
- CI `build-windows-installer.yml`: PR (paths) + manual only, `concurrency` cancel-in-progress, publishes to the rolling pre-release `installer-latest` (never `upload-artifact`: 500 MB artifact quota). Verified locally 2026-11-04: the frozen engine starts, 12 connectors connect, Neon memory works.

## Azure (resource group `IgniteAutopilot`, eastus2)

- Key Vault `kvigniteautopilot` (RBAC): ANTHROPIC-API-KEY, GEMINI-API-KEY, AUTOPILOT-DATABASE-URL, IGNITE-API-KEY, AZURE-OPENAI-API-KEY/ENDPOINT, SPOTIFY-CLIENT-ID. Add AUTOPILOT-SMTP-PASSWORD (Gmail app password), APPLE-MUSIC-TEAM-ID / KEY-ID / PRIVATE-KEY and STEAM-API-KEY when ready, always through `scripts/Set-AutopilotSecret.ps1` (hidden prompt or `-FromFile`, value never on a command line).
- Application Insights `appi-ignite-autopilot` + Log Analytics `log-ignite-autopilot` (telemetry not wired yet).
- Managed identity `id-ignite-autopilot` (Key Vault Secrets User on the vault, AcrPull on `igniteapisiuacr`).
- **Cloud node** (2026-11-04, like Ignite Chat: PR Develop → main, deploy on merge): `Dockerfile` (python 3.11-slim, `requirements-server.txt`) runs the headless engine with `AUTOPILOT_MCP_REGISTRY=mcp_servers.cloud.json` (email, memory, documents only — the test `test_cloud_runtime` forbids Windows-only imports there), token from `AUTOPILOT_ENGINE_TOKEN` (Key Vault `AUTOPILOT-ENGINE-TOKEN`), Ignite watcher and watcher emails off (the desktop engine owns them). Azure: Container App `ignite-autopilot` in `managedEnvironment-IgniteAPI-862f` (rg IgniteAPI), image `igniteapisiuacr/ignite-autopilot`, user-assigned identity for ACR pull + Key Vault refs, scale 0–1 (`scripts/ci/deploy-autopilot-aca.sh`, device-code login). Google: Cloud Run `ignite-autopilot` in `ignite-502301` / europe-west1, image in Artifact Registry `cloud-run-source-deploy`, secrets `autopilot-*` in Secret Manager, deploy via Workload Identity Federation (`scripts/ci/deploy-autopilot-cloudrun.sh`). One-time setup: `scripts/Setup-CloudDeploy.ps1`. `.github/CI.md` lists the workflows.

## Roadmap (not built yet)

Tray icon, App Insights telemetry, desktop ↔ cloud node hand-off, WhatsApp Cloud API / Zoom OAuth if the owner wants send-without-tap or cloud meeting creation.

## Related skills

- `autopilot-coding` — coding rules and mandatory tests.
