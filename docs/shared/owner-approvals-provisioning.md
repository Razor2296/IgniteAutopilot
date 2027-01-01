# Owner approvals — Key Vault, APIM and MCP clients

Cursor, Ignite Chat and Autopilot share one owner-approval path for `decide_task` / Approve.

| Client | How the owner confirms |
| --- | --- |
| Autopilot desktop | Personal Windows credential and the same authenticated alias as MCP |
| Cursor | MCP `decide_task` with engine + owner headers (see `.cursor/mcp.json`) |
| Ignite Chat | Same MCP path through APIM (see `docs/mcp-clients/cursor-ignite-chat.mcp.example.json`) |

Fail closed: without a valid owner credential mapped in Key Vault, hosted `decide_task` is rejected.

### Operational and test proposals

Open **Conciliaciones pendientes** to inspect the evidence, date and process reference. The first approval keeps the proposal open and rotates its call ID. A different person at the same approval level must confirm. A rejection while open closes the proposal immediately. Practice runs follow the same rule and never settle live payments.

### Deployment and enrollment

1. Use a maintenance window to update every writer together. Before installing the [approval SQL](../../app/dbt_objects/sql/conciliacion_pagos/payment_approval.sql), inspect existing open proposals with the query below. Resolve any duplicates through an authorized review. The unique index deliberately fails on conflicting data.
2. Install the base flow schema, relational constraints and approval SQL in that order. The Python bootstrap reads the same files. Build `rpt_flow_aprobaciones` and run `assert_payment_approval_contract` on the Neon target.
3. An administrator must bind each authorized alias in `ignite_flow.approval_identities` to the person's stable directory UUID in `person_id` and a nonempty `approval_level`. Use the same UUID for all aliases of one person. Set `enabled=false` to disable a binding. Do not enroll service identities or shared accounts. Keep identity administration separate from the decision API.
4. Configure the existing owner digest map and enroll each profile. The desktop uses its personal credential from Windows Credential Manager or the injected owner token. It needs the same digest map as the gateway. No users are enrolled automatically. At least two distinct people at one level are required to release a proposal.
5. Validate with a synthetic practice run before enabling live approvals. Confirm that replay, a second alias for the same person and a different level cannot release the report. Check the dashboard only after final confirmation.

```sql
select batch_id, count(*) as active_proposals
from ignite_flow.reconciliation_runs
where product = 'autopilot' and not es_prueba and status = 'waiting'
  and batch_id is not null and owner_proposal is not null
group by batch_id having count(*) > 1;
```

New manual drafts require the shared database. Legacy local drafts remain historical and cannot release payments through an offline decision. Review and restage any outstanding local draft against current evidence. Previously completed runs keep their historical decisions. Cross-node confirmation requires the verified workbook recovery copy in the private upload container.

### Decision handling

For a saved proposal, use `reconciliation_status` to identify the selected invoices and date. Pass the exact `pending_decision` pair to `decide_task` with the owner's explicit boolean choice and reason. If `confirmation_required` is true, another person must load the new pair. A desktop proposal card uses the same saved reference. For an operational recommendation, select one entry from `pending_decisions` and include the owner's reason. This records advice only. Existing operational settlements stay unchanged.

If a client accidentally sends a decision through `start_task`, follow `decision_redirect` from `get_task`. Recheck the selected proposal and use `decide_task` once. A task ending, timing out or being cancelled cannot establish a business decision. On a stale card or lost response, reread status before reporting the result.

Reconciliation email follows saved transitions only. A new proposal or actionable review sends a pending notice. A recorded approval or rejection sends the corresponding outcome. The first vote triggers an awaiting-confirmation notice. Only final approval can include the verified workbook. Processing failures, retries and dashboard updates remain in activity. Delivery uses the existing activity email settings.

## 1. Key Vault — `AUTOPILOT-APPROVAL-OWNERS`

Shape: JSON `{ "alias": "<lowercase SHA-256 hex of the exact credential text>", ... }`.

Store/rotate with the hidden prompt (value never on a command line):

```powershell
.\scripts\Set-AutopilotSecret.ps1 -Name AUTOPILOT-APPROVAL-OWNERS
```

Generate and store each credential in the reviewer's password manager. Only the digest belongs in the owner map. Never print a credential to a terminal. If a temporary copy was used, verify the digest and confirm secure delivery with the reviewer before removing that copy.

Confirm metadata only (do not print values):

```powershell
az keyvault secret show --vault-name kvigniteautopilot --name AUTOPILOT-APPROVAL-OWNERS --query "{name:name,enabled:attributes.enabled}" -o json
```

Container App must bind env `AUTOPILOT_APPROVAL_OWNERS` → Key Vault `AUTOPILOT-APPROVAL-OWNERS` (`scripts/ci/deploy-autopilot-aca.sh`). **Restart or redeploy ACA after creating/rotating the secret** so the process loads it (`AUTOPILOT_DISABLE_VAULT=1` on ACA means the secret must be injected as an env binding).

## 2. APIM — forward owner + engine headers

API: `ignite-autopilot-apim` / `autopilot` (path `/autopilot`). Canonical policy in repo:

`scripts/azure/apim-forward-owner-token.policy.xml`

- Requires the engine credential. On `/autopilot/mcp/agent` only, APIM maps `Authorization: Bearer <engine credential>` to `X-Autopilot-Token` when the latter header is absent.
- Forwards `X-Autopilot-Token` and `X-Autopilot-Owner-Token` to ACA
- Exclude Authorization, engine, subscription and owner credentials from diagnostics / Application Insights.
- Subscription key remains `AUTOPILOT-APIM-AUTOPILOT-KEY` (not an owner credential)

For a personal Claude remote connector, use `https://ignite-autopilot-apim.azure-api.net/autopilot/mcp/agent`.
Choose API key and send the service credential as Bearer. Claude adds the prefix.
Add `Ocp-Apim-Subscription-Key` as the extra header. Keep the personal owner credential in Codex.
This configuration does not authorize approvals. Other non-approval write tools may still be available.

## 3. MCP clients (no literals)

### Windows installer and IDEs with stdio

Install Ignite Autopilot and select **Configure personal approvals for Autopilot MCP** on the final page. Enter the personal Autopilot approval token issued to you in the Windows dialog. The name field labels the entry locally. The server identifies you using the registered token digest. No installer grants approval rights. Cancelling keeps the other tools available.

Setup generates profiles under `%LOCALAPPDATA%\IgniteAutopilot\mcp-clients`. Open **Autopilot MCP - IDE settings** from Start. Import the matching entry into the trusted user settings of your IDE. Replace any previous direct HTTP entry for the same server. Keep unrelated servers. Restart the MCP connection.

| Client | Profile |
| --- | --- |
| Codex | `codex.toml` |
| Cursor or compatible MCP client | `cursor.json` |
| VS Code | `vscode.json` |

Other stdio clients can run the installed `Ignite Autopilot.exe` with the two arguments `--run-module` and `mcp_servers.shared.ide_client`. No token belongs in the command or IDE profile. The client uses the configured Azure CLI identity and Key Vault for the service and subscription credentials, or their injected environment values. Only trusted clients should be connected to the owner profile.

The personal credential lives in Windows Credential Manager under `IgniteAutopilot/ApprovalOwner` for the current user on this PC. It is sent to APIM only for `decide_task`. The server independently verifies the token and pending call. Updates reuse the stored entry. Use **Autopilot MCP** in Start to replace it. Remove the entry from Credential Manager to disconnect that Windows profile and revoke the corresponding digest in Key Vault to revoke the credential everywhere. Silent installation generates the profiles without prompting or enrolling anyone.

### HTTP-only clients

| Client | Config |
| --- | --- |
| Cursor / APIM | `.cursor/mcp.json` uses `AUTOPILOT_MCP_AUTH`, `AUTOPILOT_OWNER_TOKEN` and `AUTOPILOT_APIM_AUTOPILOT_KEY`. |
| Ignite Chat / APIM URL | `docs/mcp-clients/cursor-ignite-chat.mcp.example.json` — same headers + `Ocp-Apim-Subscription-Key` ← `${env:AUTOPILOT_APIM_AUTOPILOT_KEY}` |

The installer publishes `AUTOPILOT_OWNER_TOKEN` from the credential saved during enrollment. Do not ask the user to set that variable or to paste the token. Inject `AUTOPILOT_MCP_AUTH` and `AUTOPILOT_APIM_AUTOPILOT_KEY` into the client process from a trusted secret store. Restart the client after installation. Check that it discovers `decide_task` at the APIM endpoint. Do not fall back to a direct container URL. Never commit values. Do not change the APIM URL or the header names to fix an approval.

On the loopback desktop MCP, `decide_task` with `reviewer` presents that alias's saved credential. On the hosted APIM connection the proof of concept keeps the session owner token and records the vote as the provisioned `reviewer` alias named on that call.

### Hosted same-chat dual approval (proof of concept)

The Cursor HTTP connection sends one session owner token for the whole chat. Julian and Razor can still both approve from that same chat because hosted `decide_task` maps the `reviewer` argument to a provisioned alias after the session token has already identified an enrolled owner.

How a same-chat pair of votes works:

1. The client keeps sending the existing `X-Autopilot-Token`, `X-Autopilot-Owner-Token` and APIM subscription key. No header name or APIM URL changes.
2. The cloud node still requires a valid session owner token. A missing or unknown token is rejected.
3. `decide_task` with `reviewer=julian` records Julian. The next call in the same chat with `reviewer=razor` records Razor, even though both calls carry the same session owner token.
4. An alias that is not in `AUTOPILOT_APPROVAL_OWNERS` is rejected. The vote is stored under the mapped alias, so the two-person rule still sees two distinct reviewers.
5. Local MCP is unchanged. On loopback, `reviewer` still selects that person's saved Windows credential. A named reviewer without that saved credential is still refused.

No APIM configuration change is required. The existing policy already forwards the session owner token. The mapping happens on the cloud node after that token is accepted.

| File | What changed | Why |
| --- | --- | --- |
| `app/backend/tools/mcp_gateway.py` | Hosted `decide_task` maps a named `reviewer` to a provisioned alias when `hosted_session_reviewer` is true. `provisioned_alias` returns only enrolled names. | One cloud chat can record Julian and Razor as distinct voters under the single session owner token. |
| `app/server/main.py` | The cloud host enables `hosted_session_reviewer`. Loopback leaves it false. | The mapping applies only off the desktop loopback engine. |
| `app/backend/core/schemas.py` | The `reviewer` field description covers the hosted mapping. | The MCP schema matches the cloud proof of concept. |
| `app/tests/unit/server/test_cloud_runtime.py` | Hosted coverage records Julian, then Razor, with one session token, and rejects an unknown alias. Loopback coverage still requires a saved credential. | The cloud path and the unchanged local path are both locked by tests. |
| `.agents/skills/autopilot-core/SKILL.md` | Reviewer guidance describes the hosted mapping and the unchanged loopback credential path. | Agents follow the same-chat cloud vote without changing local MCP. |
| `docs/shared/owner-approvals-provisioning.md` | This section. | Operators can see what changed, why, and that APIM stays as configured. |
| `README.md` | Remote-approver notes point at the hosted same-chat mapping. | The public setup text matches the cloud proof of concept. |

## 4. Durable pending proposals

Saved tests waiting for approval live in Neon (`ignite_flow.reconciliation_runs`, status `waiting`). They do **not** need the original agent session.

- `list_tasks` with `include_saved=true` → `proposal_<uuid>` + `pending_calls`
- `get_task` with that `proposal_*` run id
- `reconciliation_status` with `reconciliation_id` or `pending_only=true`

Then, only after the authenticated reviewer decides, `decide_task` with the exact `pending_decision` pair.

## 5. Verify without deciding a real proposal

1. Read-only: `reconciliation_status` / `list_tasks(include_saved=true)` for a known waiting id.
2. Auth deny: `decide_task` without `X-Autopilot-Owner-Token` → owner-required error.
3. Autopilot UI/API: hosted `/api/runs/.../approvals/...` returns 403 without an independent owner token (unit-covered).
4. Positive accept with a valid owner token needs ACA already bound to `AUTOPILOT-APPROVAL-OWNERS` (restart/deploy with Julian's OK). Do not use a live business proposal for the first proof.

## Agent rules

- Never print or commit secret values.
- Do not approve/reject/cancel real reconciliations unless Julian names them.
- Do not merge to `Develop` or deploy ACA without Julian's explicit OK.
