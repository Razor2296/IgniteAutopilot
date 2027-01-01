# Ignite Autopilot — CI/CD

| Workflow | Trigger | Action |
|----------|---------|--------|
| **Ignite Autopilot Checks** | PR → `main` / `Develop` | Ruff + pytest on Windows; Linux container build + `/health` smoke (engine token enforced, cloud connectors up) |
| **Build Windows Installer** | PR → `main` / `Develop` (paths) + manual | `packaging/build_installer.ps1` (PyInstaller onedir + Inno Setup) → `IgniteAutopilot_Setup.exe` published to the rolling pre-release **`installer-latest`** (notes carry `Commit: <sha>`) |
| **Deploy Ignite Autopilot ACA (PAYG)** | Cloud inputs on `main` or manual | Build `./Dockerfile` → `igniteapisiuacr/ignite-autopilot:<sha>` → create/update Container App `ignite-autopilot` (env `managedEnvironment-IgniteAPI-862f`, identity `id-ignite-autopilot`, Key Vault refs to `kvigniteautopilot`; 1 vCPU / 2 GiB, **scale 0–1**; scheduled desktop runs wake the payment flow as needed, MCP gateway at `/mcp/documents`) |
| **Deploy Ignite Autopilot Cloud Run (GCP)** | Cloud inputs on `main` or manual | Build → `europe-west1-docker.pkg.dev/ignite-502301/cloud-run-source-deploy/ignite-autopilot:<sha>` → Cloud Run `ignite-autopilot` (secrets from Secret Manager `autopilot-*`) |

**Actions quota (same mechanism as Ignite Chat, GitHub Free private repo):** PR checks and the installer run only on PRs (paths-filtered) or manually, never on every push; `concurrency` cancels a superseded run of the same PR (deploys queue instead); the ~100 MB installer goes to a release asset, never `upload-artifact` (500 MB artifact quota). `tests/unit/core/test_packaging.py` locks these rules.

Cloud releases follow the Docker inputs and each provider's deployment scripts and workflow.
Changes confined to documentation outside the app, the payment Function, desktop UI or tests skip both releases.
The APIM check verifies the ready image against the latest applicable commit on the first-parent history of
`main` when a merge skips Azure deployment. Publish the [payment Function](../functions/payment_ingestion/README.md)
separately.

The shared Azure registry cleanup job preserves live deployments, five recent rollback images per app,
named releases and builds from the past seven days. Older inactive revisions can require a rebuild.
Registry capacity and retained storage can still incur charges while compute is idle.

The cloud runs the **headless engine**: FastAPI with token auth (`X-Autopilot-Token` = Key Vault `AUTOPILOT-ENGINE-TOKEN`), the agent loop with every model, and the Linux connectors in `app/config/mcp_servers.cloud.json` (Gmail, memory on Neon, documents through Ignite API). The desktop window and the Windows connectors (files, this PC, Office COM, SQL Server, Steam, Spotify, WhatsApp, Zoom) stay on the PC. ACA scales 0–1; the desktop's scheduled reconciliation calls wake the node for intake. Cloud Run remains independently configured. Live extraction alerts are opt-in on the desktop and disabled in both cloud deployments.

One-time setup (registry credentials, engine token, Secret Manager copies, Workload Identity Federation): `.\scripts\Setup-CloudDeploy.ps1`.

Azure login in Actions uses the device code (SIU MFA), like Ignite Chat; set `AZURE_CREDENTIALS` for unattended deploys.
