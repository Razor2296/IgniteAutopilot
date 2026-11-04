# Ignite Autopilot — CI/CD

| Workflow | Trigger | Action |
|----------|---------|--------|
| **Ignite Autopilot Checks** | PR → `main` / `Develop` | Ruff + pytest on Windows; Linux container build + `/health` smoke (engine token enforced, cloud connectors up) |
| **Deploy Ignite Autopilot ACA (PAYG)** | push `main` | Build `./Dockerfile` → `igniteapisiuacr/ignite-autopilot:<sha>` → create/update Container App `ignite-autopilot` (env `managedEnvironment-IgniteAPI-862f`, identity `id-ignite-autopilot`, Key Vault refs to `kvigniteautopilot`) |
| **Deploy Ignite Autopilot Cloud Run (GCP)** | push `main` | Build → `europe-west1-docker.pkg.dev/ignite-502301/cloud-run-source-deploy/ignite-autopilot:<sha>` → Cloud Run `ignite-autopilot` (secrets from Secret Manager `autopilot-*`) |

The cloud runs the **headless engine**: FastAPI with token auth (`X-Autopilot-Token` = Key Vault `AUTOPILOT-ENGINE-TOKEN`), the agent loop with every model, and the Linux connectors in `app/config/mcp_servers.cloud.json` (Gmail, memory on Neon, documents through Ignite API). The desktop window and the Windows connectors (files, this PC, Office COM, SQL Server, Steam, Spotify, WhatsApp, Zoom) stay on the PC. Scale 0–1 replica; Ignite API notifications and watcher emails stay on the desktop engine to avoid duplicates.

One-time setup (registry credentials, engine token, Secret Manager copies, Workload Identity Federation): `.\scripts\Setup-CloudDeploy.ps1`.

Azure login in Actions uses the device code (SIU MFA), like Ignite Chat; set `AZURE_CREDENTIALS` for unattended deploys.
