---
name: autopilot-coding
description: "Ignite Autopilot coding standards: Git on Develop only, explicit imports, no hardcoding (config/autopilot.env + Key Vault), logger in every module, no print(), English docstrings on every function/class, documented constants, Pydantic V2 with Field descriptions, try/except at I/O boundaries, async-first with Windows Proactor constraints, MCP server rules, and the pre-push gate. Use when writing, reviewing or refactoring any Autopilot code or tests."
---

# Skill: Coding rules (Ignite Autopilot)

## Critical rules

0. **Git** — never create branches; everything goes on **`Develop`** unless the user explicitly asks otherwise.
1. **Explicit imports** — never `from x import *`.
2. **No hardcoding** — models, ports, thresholds, folders live in `app/config/autopilot.env` (versioned, non-secret) with env / user `.env` overrides. Secrets only through `get_secret()` (env, then Key Vault `kvigniteautopilot`); never log or return them.
3. **Logging** — every module defines `logger` right after the imports (`get_logger("<name>")` in the engine, `setup_server_logging()` in MCP servers, `logging.getLogger(__name__)` in tests). `print()` is forbidden (stdout is the MCP protocol channel).
4. **Docstrings** — English docstring on every function, method, nested helper, class and test; module-level UPPER_CASE constants get an attribute docstring on the next line.
5. **Pydantic V2** — DTOs in `backend/core/schemas.py`, every field with `Field(description=...)`.
6. **I/O boundaries** — disk, network, subprocess, database and SDK calls catch specific exceptions and log; a failing watcher/connector never stops the engine.
7. **Async on Windows** — the engine runs on the Proactor loop (MCP stdio needs subprocesses): database work uses sync psycopg in `asyncio.to_thread`; MCP sessions are entered/exited in the same task (`asyncio.timeout`, not `wait_for`).
8. **MCP servers** — annotate every tool (`read_only_hint`, `destructive_hint`, `open_world_hint`) because the approval policy is derived from them; unannotated = destructive. Confine paths with `confine()`. Writes keep a backup.
8a. **Environment (Snapdragon X / ARM64 PC, x64 Python 3.11 under emulation)** — the venv lives in `%LOCALAPPDATA%\IgniteAutopilot\venv`, **never inside OneDrive**: .NET Framework refuses to load `pythonnet\runtime\Python.Runtime.dll` from a OneDrive path ("Failed to resolve Python.Runtime.Loader.Initialize") and the window never opens. CoreCLR is not an option on x64 Python here (the installed .NET 8 is ARM64, hostfxr error 0xc1). `pythonnet==3.1.0` is pinned (same as Ignite Chat). `run_autopilot.bat` creates the venv on first run.
9. **Frontend** — model text through `renderMarkdown()`, other text through `textContent`/`escapeHtml`; append nodes, never `innerHTML +=` a container; the page never sees the engine token.

## Mandatory tests

Tests live in `app/tests/unit/<layer>/`, one folder per backend layer (same as Ignite Chat); a new module gets its test in the matching folder.

- `core/` — `test_code_policies.py` (logger, no print, docstrings, documented constants over `backend`, `server`, `mcp_servers`, `tests`), `test_policy.py`, `test_runs.py`.
- `processors/` — `test_agent_loop.py`, `test_brains.py`, `test_compatible_brains.py` (Grok/DeepSeek), `test_action_tracking.py` (every tool call tracked, per-action email policy, run summary lists all actions). `server/` — `test_server_auth.py`. `voice/` — `test_voice_processor.py`.
- `tools/` — `test_mcp_host.py`, `test_memory.py`. `integrations/` — `test_notifier.py`, `test_watchers.py` (includes MCP tool watches: read-only only, empty output silent).
- `mcp_servers/` — `test_confinement.py`, `test_spotify.py`, `test_apple_music.py`, `test_steam.py`, `test_steam_wishlist.py`, `test_steam_session.py`, `test_whatsapp_zoom.py`, `test_office.py`, `test_databases.py` (read-only SQL guard), `test_reconciliation.py`, `test_documents.py` (Ignite API mocked).
- `frontend/` — `test_frontend_assets.py` (assets resolve, sanitizer before app.js, no `innerHTML +=`, every enabled connector has a thinking phrase).
- Pre-push gate: `& "$env:LOCALAPPDATA\IgniteAutopilot\venv\Scripts\python.exe" -m pytest` → 0 failed and `... -m ruff check app` → clean.

## Related skills

- `autopilot-core` — architecture, policy, product scope.
