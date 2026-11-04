---
name: autopilot-coding
description: "Ignite Autopilot coding standards (aligned with Ignite Chat's buenas-practicas-coding): Git on Develop only, top-level explicit imports with guarded optional deps, no hardcoding (config/autopilot.env + Key Vault), logger in every module, no print(), English docstrings, documented constants, Pydantic V2 with Field descriptions, try/except at I/O boundaries with handlers that log or raise, scope safety, async-first with Windows Proactor constraints, no console windows, PII redaction before Neon, dependency floors + pip-audit, MCP server rules and the pre-push gate. Use when writing, reviewing or refactoring any Autopilot code or tests."
---

# Skill: Coding rules (Ignite Autopilot)

Most rules are enforced by `app/tests/unit/core/test_code_policies.py` over every layer (`backend`, `server`, `mcp_servers`, `tests`, `launcher.py`); a violation fails the suite with the exact `file:line`.

## Critical rules

0. **Git** — never create branches; everything goes on **`Develop`** unless the user explicitly asks otherwise. Releases reach `main` through a PR (`Develop` → `main`), which deploys the cloud node.
1. **Imports** — all imports at the top of the module, never inside a function or class, never `from x import *`. Optional or OS-specific dependencies (pywin32, pyodbc, winreg, httpx2…) are imported in a top-level `try: … except ImportError: name = None` and the code that needs them raises a user-safe `ToolError` / logs when they are missing (graceful degradation; e.g. Neon and SQLite keep working where SQL Server is unavailable). *(test_imports_only_at_module_top, test_no_wildcard_imports)*
2. **No hardcoding** — models, ports, thresholds, folders live in `app/config/autopilot.env` (versioned, non-secret) with env / user `.env` overrides. Secrets only through `get_secret()` (env, then Key Vault `kvigniteautopilot`); never log, print or return them. New secrets are stored with `scripts/Set-AutopilotSecret.ps1` (value never on a command line).
3. **Logging** — every module defines `logger` right after the imports (`get_logger("<name>")` in the engine, `setup_server_logging()` in MCP servers, `logging.getLogger(__name__)` in tests) and logs key decisions, fallbacks and failures. `print()` is forbidden (stdout is the MCP protocol channel). HTTP client loggers are capped at WARNING (URLs may carry keys). Logs rotate (engine 2 MB × 5, test run log 5 MB × 3).
4. **Docstrings** — English docstring on every function, method, nested helper, class and test; module-level UPPER_CASE constants (plain or annotated) get an attribute docstring on the next line. Comments are English and only state what the code cannot (constraints), never narrate it.
5. **Pydantic V2** — DTOs in `backend/core/schemas.py`; every field `Field(..., description=...)`. *(test_pydantic_fields_have_descriptions)*
6. **I/O boundaries** — disk, network, subprocess, database, OS API (`windll`, registry) and external-data parsing run inside `try` with **specific** exceptions, or the function documents `Raises:`; every `except` logs (with context, never secrets) or re-raises — no silent `pass`/`continue`/`return`. Pure functions have no `try`. A failing watcher/connector never stops the engine; MCP tools turn failures into a user-safe `ToolError`. *(test_io_boundaries_are_guarded)*
6a. **Scope safety** — initialize locals before `try` when they are used after it; guard nullable references (`if obj is not None`).
7. **Async on Windows** — the engine runs on the Proactor loop (MCP stdio needs subprocesses): network I/O with `httpx.AsyncClient`; blocking work (sync psycopg, COM, file scans) in `asyncio.to_thread`; MCP sessions are entered/exited in the same task (`asyncio.timeout`, not `wait_for`); no new `threading.Thread` where asyncio fits.
7a. **No console windows** — every `subprocess.run/Popen` passes `creationflags=NO_WINDOW` (`settings.NO_WINDOW` / `mcp_servers.shared.common.NO_WINDOW`); the windowless engine must never flash a CMD window. *(test_subprocesses_never_open_a_console_window)*
8. **MCP servers** — annotate every tool (`read_only_hint`, `destructive_hint`, `open_world_hint`) because the approval policy is derived from them; unannotated = destructive. Confine paths with `confine()`. Writes keep a backup (`backup_file`). Prefer a dedicated tool over `run_command` (the agent prompt forbids ad-hoc scripts/pip installs).
8a. **Environment (Snapdragon X / ARM64 PC, x64 Python 3.11 under emulation)** — the venv lives in `%LOCALAPPDATA%\IgniteAutopilot\venv`, **never inside OneDrive**: .NET Framework refuses to load `pythonnet\runtime\Python.Runtime.dll` from a OneDrive path and the window never opens. `pythonnet==3.1.0` is pinned (same as Ignite Chat). `run_autopilot.bat` creates the venv on first run.
8c. **Packaged app** — never assume `python -m`: start processes through `backend/core/runtime` (`engine_command`, `module_command`, `frozen_args`) so the PyInstaller exe works; a new MCP server must live under `mcp_servers/` (collected by the build). Workflows keep the Actions-quota rules (PR/manual only, `concurrency`, installer to the `installer-latest` release, no artifacts). *(core/test_runtime.py, core/test_packaging.py)*
8b. **Cloud-safe engine** — `server/`, `backend/` and the connectors in `config/mcp_servers.cloud.json` import nothing Windows-only (the Linux image runs them). *(server/test_cloud_runtime.py)*
9. **Frontend** — model text through `renderMarkdown()`, other text through `textContent`/`escapeHtml`; append nodes, never `innerHTML +=` a container; the page never sees the engine token; localStorage JSON through `safeJsonParse`; links only http(s) through `open_external`.
10. **Privacy (from Ignite Chat's PIIShield)** — memory written to Neon goes through `backend/tools/guardrails.redact_for_memory` (emails, phones, DNI, Luhn-valid cards, API keys / DB URLs / bearer tokens → `[REDACTED_*]`; amounts, dates, RUC and invoice numbers are kept). The agent still sees real values while working. Toggle: `AUTOPILOT_MEMORY_REDACT_PII`.
11. **Dependencies** — `requirements-server.txt` is the portable engine (Linux image); `requirements.txt` = `-r requirements-server.txt` + desktop (pywebview, pythonnet, pyodbc, pywin32) + dev. Patched floors: `cryptography>=50.0.2` (ARM64-only cap `<47`), `pypdf>=6.21.2`; PyPDF2 is banned. Run `pip-audit` in an isolated venv against `pip freeze` of the app venv during maintenance (target: 0 known vulnerabilities; last run 2026-11-04: 0). *(core/test_dependency_floors.py)*

## Mandatory tests

Tests live in `app/tests/unit/<layer>/`, one folder per backend layer (same as Ignite Chat); a new module gets its test in the matching folder.

- `core/` — `test_code_policies.py` (logger, no print, docstrings, documented constants, top-level imports, no wildcard, guarded I/O + handlers that log/raise, Pydantic descriptions, no console windows), `test_dependency_floors.py`, `test_logging_policy.py`, `test_runtime.py` (frozen exe dispatch), `test_packaging.py` (build bundles every server, per-user installer with autostart, Actions-quota rules), `test_policy.py`, `test_runs.py`.
- `processors/` — `test_agent_loop.py`, `test_brains.py`, `test_compatible_brains.py` (Grok/DeepSeek), `test_action_tracking.py` (every tool call tracked, per-action email policy, run summary lists all actions, friendly approval fields). `server/` — `test_server_auth.py`, `test_cloud_runtime.py`. `voice/` — `test_voice_processor.py`.
- `tools/` — `test_mcp_host.py`, `test_memory.py`, `test_guardrails.py` (PII redacted, business data kept). `integrations/` — `test_notifier.py`, `test_watchers.py` (MCP tool watches: no approval-needing tools, empty output silent).
- `mcp_servers/` — `test_confinement.py`, `test_spotify.py`, `test_apple_music.py`, `test_steam.py`, `test_steam_wishlist.py`, `test_steam_session.py`, `test_whatsapp_zoom.py`, `test_office.py`, `test_databases.py` (read-only SQL guard), `test_reconciliation.py`, `test_documents.py` (Ignite API mocked).
- `frontend/` — `test_window_and_welcome.py` (window fits the screen, composer never off-screen, horizontal send icon, display-only welcome), `test_frontend_assets.py` (assets resolve, sanitizer before app.js, no `innerHTML +=`, every enabled connector has a thinking phrase).
- Pre-push gate: `& "$env:LOCALAPPDATA\IgniteAutopilot\venv\Scripts\python.exe" -m pytest` → 0 failed and `... -m ruff check app` → clean. CI repeats both on Windows plus a Linux container smoke test.

## Related skills

- `autopilot-core` — architecture, policy, product scope, cloud node.
- Ignite Chat `buenas-practicas-coding` — the source of rules 1, 5, 6, 10 and 11.
