# Ignite Autopilot

Your personal agent for Windows. Autopilot does Codex-style tasks on your folders and code, uses the programs on your PC, reads and writes your Gmail, remembers what it did (Neon + pgvector), watches your computer and emails you every activity, including every file that passes through Ignite API.

Everything it can touch goes through **MCP**. The brain is **Claude**. The window looks like **Codex** and behaves like **WhatsApp**.

## Run it

```powershell
.\run_autopilot.bat
```

The launcher starts the local engine (`127.0.0.1:8765`) in the background if it is not running, then opens the window. The engine keeps watching and notifying when the window is closed.

Requirements: Python 3.11 x64 and an Azure CLI session (`az login`) with access to Key Vault `kvigniteautopilot`. On first run the script creates the venv in `%LOCALAPPDATA%\IgniteAutopilot\venv` and installs `requirements.txt`. The venv must stay outside OneDrive: .NET Framework will not load pythonnet's DLL from a OneDrive folder, and the window would not open.

## What is connected

| Connector | What it does | Approval |
|---|---|---|
| Archivos y código (`workspace`) | list, read, search, edit (with backups), run commands | commands and deletes |
| Este equipo (`system`) | health, processes, installed programs, open apps | killing processes |
| Gmail (`email`) | read the inbox, notify you, send emails | emails to others |
| Memoria (`memory`) | remember, recall, index documents in Neon | — |
| Spotify (`spotify`) | your taste, search, playlists (create/add), playback | removing songs |
| PostgreSQL, SQLite | registered, disabled until configured | — |

"Aprobar por mí" in the composer runs destructive and external actions without asking, for that task only.

## Pending setup

1. **Gmail**: create an app password in your Google account and store it as `AUTOPILOT-SMTP-PASSWORD` in `kvigniteautopilot`. Until then, notifications are logged but not sent.
2. **Ignite API notifications**: set `RAG_PERSIST_ENABLED=true` in Ignite API (after the hackathon freeze on 2026-11-16) so extractions land in `ignite.extractions`.

## Tests

```powershell
$py = "$env:LOCALAPPDATA\IgniteAutopilot\venv\Scripts\python.exe"
& $py -m pytest
& $py -m ruff check app
```

Project skills: `.agents/skills/autopilot-core` (architecture) and `.agents/skills/autopilot-coding` (rules).
