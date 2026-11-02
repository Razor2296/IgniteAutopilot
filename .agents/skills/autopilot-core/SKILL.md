---
name: autopilot-core
description: "Ignite Autopilot architecture and product scope: local engine (FastAPI on 127.0.0.1 + token), MCP host for every capability, Claude agent loop, owner approval policy, Neon RAG (schema autopilot), activity log emailed, watchers (Ignite API extractions, folders, health), Codex layout with WhatsApp UX, Azure resources. Use when adding a capability, connector, watcher, UI view, or touching policy, memory, notifications or deployment."
---

# Skill: Ignite Autopilot core

## Product (owner decisions, 2026-11-01)

- Autopilot is the **agent** of the Ignite family (Ignite Chat is the assistant, frozen as POC). It does Codex-style tasks on the user's folders and code, personalized to the programs installed on the PC, and acts on its own within the approval policy.
- **Everything goes through MCP.** New capability = new MCP server (own, in `app/mcp_servers/`, or external in `app/config/mcp_servers.json`). The engine never gains a hardcoded integration.
- **Every activity is emailed** to the user (runs and watcher events), stored locally (`activity.db`) and remembered in Neon.
- **Every file processed by Ignite API is emailed** (watcher on `ignite.extractions`, read-only). Requires `RAG_PERSIST_ENABLED=true` in Ignite API (pending: Ignite API is frozen until the GitLab hackathon results on 2026-11-16).

## Architecture

- `app/launcher.py` — pywebview window + `DesktopBridge`. Starts the engine detached if `/health` fails. The engine token stays in Python (never in JS).
- `app/engine/server.py` — FastAPI on `127.0.0.1:8765`; `/health` public, every `/api/*` requires `X-Autopilot-Token` (random 256-bit, `<data>/engine_token`, `hmac.compare_digest`, fails closed). Lifespan opens and closes MCP sessions in the same task.
- `app/engine/mcp_host.py` — stdio + streamable HTTP (mcp SDK 2.x). Child env = allowlist (`CHILD_ENV_ALLOWLIST`) + explicit registry `env`; secrets only via `{secret:ENV_NAME}`. Tool names `<server>__<tool>`. Use `asyncio.timeout` (never `wait_for`) around session setup: anyio cancel scopes must exit in the task that entered them.
- `app/engine/agent.py` — provider-agnostic tool-use loop (default `AUTOPILOT_MODEL=anthropic:claude-sonnet-5-5`; the composer's model picker sends `RunRequest.model`, validated against `AUTOPILOT_MODELS`), max steps, history trim that never starts on an orphan `tool_result`, memories injected in the **system prompt** only. Voice turns append `VOICE_TURN_RULES` (short spoken answers, same contract as Ignite Chat's `VOICE_TURN_LABEL`).
- `app/engine/brains.py` — threads are stored in Anthropic block format; each brain translates: **Anthropic** (SDK; foreign keys stripped), **Azure OpenAI** (Chat Completions + function calling over httpx; supports the v1 endpoint `…/openai/v1` with `model` in the body *and* the classic `/openai/deployments/<model>` + api-version; key `api-key` header), **Gemini** (generateContent + functionDeclarations with `parametersJsonSchema`, OpenAPI-subset fallback; `thoughtSignature` kept in `_gemini_signature` and echoed back; functionResponse needs the tool name). Verified live 2026-11-01 with a tool call on Claude Sonnet 5.5, GPT-4.1 Mini and Gemini 3.8 Flash.
- `app/engine/policy.py` — risk from MCP annotations: read-only → READ; non-destructive closed-world → WRITE; non-destructive open-world → EXTERNAL; anything else or unannotated → DESTRUCTIVE. READ/WRITE run alone; DESTRUCTIVE/EXTERNAL wait for approval unless "Aprobar por mí". Registry `risk_overrides` win. Writes must be reversible (workspace keeps backups in `<data>/backups`).
- `app/engine/memory.py` — Neon pgvector `autopilot.memories` (768-d `gemini-embedding-001`, normalized). **Sync psycopg in `asyncio.to_thread`**: async psycopg cannot run on Windows' Proactor loop, which MCP stdio requires. Schema setup behind a lock. Search path `autopilot,public,extensions` (pgvector lives in `extensions`).
- `app/engine/watchers.py` — Ignite (read-only connection), folders (snapshot diff, baseline on first scan), health (thresholds + 6 h cooldown). State in `<data>/watch_state.json`.
- `app/engine/notifier.py` — Gmail SMTP/IMAP with an app password (`AUTOPILOT-SMTP-PASSWORD` in Key Vault). Missing password = warning, never a crash.
- Data dir: `%LOCALAPPDATA%\IgniteAutopilot` (threads, activity.db, logs, backups, token, optional `.env` and `mcp_servers.json` overrides).

## Own MCP servers

| Server | Tools (risk) |
|---|---|
| `workspace` | list_roots, list_dir, read_file, search_text (read); write_file, edit_file (write, backup); run_command, delete_path (destructive) |
| `system` | system_health, list_processes, installed_programs (read); open_app_or_file (write); kill_process (destructive) |
| `email` | list_inbox, read_email (read); notify_me (write); send_email (external) |
| `memory` | recall (read); remember, index_document (write) |
| `spotify` | my_profile, top_items, recently_played, search, my_playlists, now_playing (read); connect_account, create_playlist, add_to_playlist, play, pause, next_track (write: own account, reversible); remove_from_playlist (destructive) |

Spotify (2026-11-01): Web API with OAuth **PKCE** (no client secret). Client ID in Key Vault `SPOTIFY-CLIENT-ID`: Spotify app "Ignite Autopilot" (created 2026-11-01, development mode, Web API, 32-hex Client ID). `/authorize` redirects to login even for unknown IDs, so validate with `probe_client` (token endpoint: `invalid_grant` = real app, `invalid_client` = wrong ID). Redirect `http://127.0.0.1:8766/callback` must be registered in the Spotify dashboard. First tool call without a token opens the browser; the one-shot loopback listener captures the code (`state` checked, 180 s timeout). Tokens are stored encrypted with **DPAPI** (`mcp_servers/secure_store.py`, per-user + entropy) in `<data>/spotify_token.bin` and refreshed automatically (old refresh token kept when Spotify omits a new one). Playlist endpoints try the new `/items` and `/me/playlists` paths first and fall back to `/tracks` and `/users/{id}/playlists` on 404. Playback control needs Premium.

Paths are confined to `AUTOPILOT_WORKSPACE_ROOTS` (`confine()` raises `AccessDenied`, a `ToolError` whose message reaches Claude). Servers log to stderr only (stdout is the protocol).

## UI (Codex layout, WhatsApp UX)

- Codex: left rail (Tareas, Actividad, Conectores, Vigilancia, tema, Personalizar), sidebar with Nueva tarea / Proyectos / Recientes, centered empty state "¿Qué hacemos en <proyecto>?", composer with context chips, "Aprobar por mí" toggle, model label.
- WhatsApp: palette and bubbles of Ignite Chat, tails on the first bubble of a run, ticks (sent → delivered → read/blue when the run ends), "escribiendo…" / "esperando tu aprobación…" in the header, unread badges on threads, pill composer and search.
- **Ported from Ignite Chat (2026-11-01):**
  - *Thinking phrases* in the typing bubble and header: rotating phrases chosen from the prompt topic (code, email, music, machine, folders, memory); every `tool_call` replaces them with the real action (`SERVER_PHRASES`: "Trabajando en tus archivos…", "Consultando tu Gmail…").
  - *Voice notes*: mic swaps with send (`.composer.has-content`); recording bar with live waveform, timer, discard (also Esc) and send; max 5 min. The user bubble is **only** the WhatsApp voice player (play/pause, waveform progress, 1x/1.5x/2x, duration) — **no transcript is shown** (owner decision 2026-11-01); a failed transcription removes the bubble and shows a toast. Transcription: `POST /api/transcribe` → `engine/voice.py` (Gemini `AUTOPILOT_STT_MODEL`, inline audio, key in header), which also stores the audio in `<data>/voice/vn_<id>.<ext>` and returns `voice_id`. The run carries `voice=true`, `voice_id`, `voice_seconds`; a reopened chat loads the audio lazily on play through `GET /api/voice/{voice_id}` (id regex-validated).
  - *Steps hidden* (owner decision 2026-11-01): tool step cards are hidden (`body:not(.show-steps) .step`); the chat shows only the model's messages and the live thinking phrase; approval cards always stay visible. "Personalizar → Pasos de herramientas" re-enables them (`prefs.showSteps`).
  - *Read aloud*: replies to voice notes are spoken with `speechSynthesis` (Spanish voice, Markdown stripped); header speaker toggle, persisted in prefs; recording or sending cancels speech.
  - *Mic = Ignite Chat behaviour*: VAD (time-domain RMS > 0.018 for 200 ms = speech; 1.8 s of silence after speech auto-sends, 1.2 s in calls); click the mic again to send now; silent captures are discarded and listening resumes; **voice loop**: after the spoken reply ends the mic reopens until the user discards (trash/Esc), types, or 12 s pass without speech; **barge-in**: while Autopilot speaks, a louder-threshold monitor reopens the mic when the user talks; max 5 min per note.
  - *Call mode*: header phone button opens a WhatsApp call overlay (pulsing avatar, status Escuchando/Pensando/Hablando, timer, live wave, mute, hang up/Esc); loop and read-aloud are forced on; messages keep landing in the chat behind.
- *Provider logos + user photo* (Ignite Chat assets `frontend/assets/<provider>-color.svg`): threads store `model` (`provider:model`); the chat header and the Recientes rows show that provider's logo, the picker shows logos on every option and on the button. No avatars beside bubbles (WhatsApp 1:1 rule). The user's photo (Personalizar → Tu foto; center-cropped 256 px JPEG in `localStorage['autopilot.avatar']`, never sent to the engine or model) replaces the rail initial.
- *Model picker*: Codex-style "Model ▾" menu grouped by provider (Anthropic / OpenAI (Azure) / Google Gemini), choice persisted in prefs.
- Tool calls render as step cards (server · tool, status chip, collapsible input/output); approvals as amber cards with Aprobar/Rechazar.
- Security: model text only via `renderMarkdown()` (DOMPurify), everything else via `textContent`/`escapeHtml`; links open through `open_external` (http/https only); never `innerHTML +=` on a container.

## Azure (resource group `IgniteAutopilot`, eastus2)

- Key Vault `kvigniteautopilot` (RBAC): ANTHROPIC-API-KEY, GEMINI-API-KEY, AUTOPILOT-DATABASE-URL, IGNITE-API-KEY, AZURE-OPENAI-API-KEY/ENDPOINT. Add AUTOPILOT-SMTP-PASSWORD (Gmail app password) and SPOTIFY-* when ready.
- Application Insights `appi-ignite-autopilot` + Log Analytics `log-ignite-autopilot` (telemetry not wired yet).
- Managed identity `id-ignite-autopilot` (Key Vault Secrets User on the vault, AcrPull on `igniteapisiuacr`). A future cloud node runs in the **same Container Apps environment as Ignite API** (`managedEnvironment-IgniteAPI-862f`, rg IgniteAPI) with images in `igniteapisiuacr`.

## Roadmap (not built yet)

Database connectors (SQL Server/Postgres/SQLite detection), voice in the composer, tray icon + autostart, Windows installer, App Insights telemetry, cloud node on ACA, Ignite API `extract_document` tool.

## Related skills

- `autopilot-coding` — coding rules and mandatory tests.
