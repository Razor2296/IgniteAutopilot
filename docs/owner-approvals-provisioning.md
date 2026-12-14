# Owner approvals — what Julian / admin must provision

This branch wires Cursor, Ignite Chat and Autopilot so owner decisions (`decide_task`) work with **Key Vault** and **APIM**. It does **not** create secrets, change live APIM, or deploy Container Apps. Apply the steps below once in your subscription.

## Goal

Approvals from:

| Client | How the owner confirms |
| --- | --- |
| Autopilot desktop | Approve / Reject in the window (local engine auth) |
| Cursor | MCP `decide_task` with engine + owner headers |
| Ignite Chat | Same MCP path through APIM after the user confirms |

Fail closed: without a valid owner credential mapped in Key Vault, hosted `decide_task` is rejected.

## 1. Key Vault — `AUTOPILOT-APPROVAL-OWNERS`

1. For each reviewer, generate a distinct high-entropy credential (at least 32 random bytes, hex-encoded) in a password manager. Never paste it into chat, commits, prompts or logs.
2. Build a JSON object: `{ "alias": "<lowercase SHA-256 hex of the exact credential text>", ... }`. Aliases: letters, digits, `_` or `-`, max 48 characters.
3. Store it with the repo helper (hidden prompt, value never on the command line):

   ```powershell
   .\scripts\Set-AutopilotSecret.ps1 -Name AUTOPILOT-APPROVAL-OWNERS
   ```

4. Confirm the Container App secret binding exists as env `AUTOPILOT_APPROVAL_OWNERS` → Key Vault reference `AUTOPILOT-APPROVAL-OWNERS` (see `scripts/ci/deploy-autopilot-aca.sh` optional bind). Refresh / restart the app after creating or rotating the secret. Do **not** put the JSON in GitHub Actions variables or in this repo.

## 2. APIM — forward owner + engine headers

1. Open product / API for Autopilot MCP (`ignite-autopilot-apim`, paths under `/autopilot`).
2. Apply the inbound policy fragment in `scripts/azure/apim-forward-owner-token.policy.xml` (or merge its `set-header` / `check-header` rules into the existing API policy).
3. Ensure HTTPS only; exclude `X-Autopilot-Token` and `X-Autopilot-Owner-Token` from diagnostics, traces and Application Insights.
4. Subscription key for Autopilot MCP remains `AUTOPILOT-APIM-AUTOPILOT-KEY` (already referenced from Key Vault in `mcp_servers.remote.json` / cloud registry). Do not reuse that key as an owner credential.

Header names (also in `app/config/modules.json` → `mcp_gateway`):

- Engine: `X-Autopilot-Token`
- Owner: `X-Autopilot-Owner-Token`

## 3. Clients

- **Cursor / Ignite Chat**: after the signed-in reviewer explicitly confirms, send `decide_task` with `run_id`, `call_id`, JSON boolean `approved`, optional `reason`, plus both headers. Never auto-approve.
- **Autopilot desktop**: no APIM owner header; local engine authentication continues to apply for the Approve button.

## 4. Verify (read-only)

1. `az keyvault secret show --vault-name kvigniteautopilot --name AUTOPILOT-APPROVAL-OWNERS` (metadata only; do not print the value).
2. From a trusted client, call `list_tasks` / `get_task` then `decide_task` with a **non-production** pending call using a test owner credential.
3. Confirm Neon records the owner alias (not the raw credential).

## Out of scope for agents

- Do not create or rotate the live secret.
- Do not run `az apim` / portal changes unless Julian asks.
- Do not deploy ACA/Cloud Run as part of a code PR.
- Do not publish historical reconciliation lots unless Julian names their run ids.
