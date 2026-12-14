#!/usr/bin/env bash
# Create or update the ignite-autopilot Container App (headless engine) after the CI image build.
# Pulls the image and reads Key Vault secrets with the user-assigned identity id-ignite-autopilot
# (AcrPull on the registry, Key Vault Secrets User on kvigniteautopilot); no registry password on the app.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=az-retry.sh
source "${SCRIPT_DIR}/az-retry.sh"

: "${AZURE_SUBSCRIPTION_ID:?}"
: "${RESOURCE_GROUP:?}"
: "${CONTAINER_APP_NAME:?}"
: "${CONTAINER_ENV:?}"
: "${ACR_LOGIN_SERVER:?}"
: "${IMAGE_NAME:?}"
: "${GITHUB_SHA:?}"
: "${KEY_VAULT_NAME:?}"
: "${IDENTITY_ID:?}"

IMAGE_TAG="${IMAGE_TAG:-${GITHUB_SHA}}"
IMAGE="${ACR_LOGIN_SERVER}/${IMAGE_NAME}:${IMAGE_TAG}"
KV_BASE="https://${KEY_VAULT_NAME}.vault.azure.net/secrets"
echo "Deploying ${IMAGE}"

az account set --subscription "${AZURE_SUBSCRIPTION_ID}"
IDENTITY_CLIENT_ID="$(az identity show --ids "${IDENTITY_ID}" --query clientId -o tsv)"

# "ENV_NAME:KV-SECRET-NAME" — required first, then optional (bound only when present in Key Vault).
REQUIRED=("AUTOPILOT_ENGINE_TOKEN:AUTOPILOT-ENGINE-TOKEN" "AUTOPILOT_APIM_IGNITE_KEY:AUTOPILOT-APIM-IGNITE-KEY")
OPTIONAL=(
  "ANTHROPIC_API_KEY:ANTHROPIC-API-KEY"
  "GEMINI_API_KEY:GEMINI-API-KEY"
  "AZURE_OPENAI_API_KEY:AZURE-OPENAI-API-KEY"
  "AZURE_OPENAI_ENDPOINT:AZURE-OPENAI-ENDPOINT"
  "GROK_API_KEY:GROK-API-KEY"
  "DEEPSEEK_API_KEY:DEEPSEEK-API-KEY"
  "AUTOPILOT_DATABASE_URL:AUTOPILOT-DATABASE-URL"
  "AUTOPILOT_RECONCILIATION_AZURE_SQL:AUTOPILOT-RECONCILIATION-AZURE-SQL"
  "IGNITE_API_KEY:IGNITE-API-KEY"
  "AUTOPILOT_SMTP_PASSWORD:AUTOPILOT-SMTP-PASSWORD"
)

SECRET_BINDINGS=()
SECRET_ENVS=()
bind() {
  local env_name="${1%%:*}" kv_name="${1##*:}"
  local ref_name
  ref_name="$(echo "${kv_name}" | tr '[:upper:]' '[:lower:]')"
  SECRET_BINDINGS+=("${ref_name}=keyvaultref:${KV_BASE}/${kv_name},identityref:${IDENTITY_ID}")
  SECRET_ENVS+=("${env_name}=secretref:${ref_name}")
}
for pair in "${REQUIRED[@]}"; do
  if ! az keyvault secret show --vault-name "${KEY_VAULT_NAME}" --name "${pair##*:}" -o none 2>/dev/null; then
    echo "::error::${KEY_VAULT_NAME}/${pair##*:} is missing (run scripts/Setup-CloudDeploy.ps1 once)."
    exit 1
  fi
  bind "${pair}"
done
for pair in "${OPTIONAL[@]}"; do
  if az keyvault secret show --vault-name "${KEY_VAULT_NAME}" --name "${pair##*:}" -o none 2>/dev/null; then
    bind "${pair}"
  else
    echo "NOTE: ${KEY_VAULT_NAME}/${pair##*:} not found — ${pair%%:*} stays unset."
  fi
done

# Non-secret runtime wiring; models, prompts and tuning ship in the image (app/config/autopilot.env).
ENV_VARS=(
  "AUTOPILOT_HOST=0.0.0.0"
  "AUTOPILOT_PORT=8765"
  "AUTOPILOT_DATA_DIR=/data"
  "AUTOPILOT_MCP_REGISTRY=mcp_servers.cloud.json"
  "AUTOPILOT_DISABLE_VAULT=1"
  "AUTOPILOT_IGNITE_WATCH_ENABLED=false"
  "AUTOPILOT_NOTIFY_WATCHERS=false"
  "AUTOPILOT_RUNTIME_MODE=local"
  "AUTOPILOT_EXPOSE_MCP_SERVERS=documents;agent"
  "AZURE_CLIENT_ID=${IDENTITY_CLIENT_ID}"
  "AUTOPILOT_BLOB_INGESTION_ENABLED=${AUTOPILOT_BLOB_INGESTION_ENABLED:-false}"
  "AUTOPILOT_BLOB_ACCOUNT_URL=${AUTOPILOT_BLOB_ACCOUNT_URL:-}"
  "AUTOPILOT_BLOB_RAW_CONTAINER=${AUTOPILOT_BLOB_RAW_CONTAINER:-raw-documents}"
  "AUTOPILOT_MCP_UPLOAD_CONTAINER=${AUTOPILOT_MCP_UPLOAD_CONTAINER:-mcp-staging}"
  "${SECRET_ENVS[@]}"
)
SUFFIX="g$(echo "${GITHUB_SHA}" | cut -c1-7)"
# Scale to zero like the other Ignite apps (owner decision 2026-11-10: POC, no always-on cost); the payment-flow watcher
# runs while the app is awake. 2 GiB because clamscan loads ClamAV's signatures per scan.
RESOURCES=(--cpu 1 --memory 2.0Gi --min-replicas 0 --max-replicas 1)

if ! az containerapp show -g "${RESOURCE_GROUP}" -n "${CONTAINER_APP_NAME}" -o none 2>/dev/null; then
  echo "Creating ${CONTAINER_APP_NAME} in ${CONTAINER_ENV} ..."
  az_retry az containerapp create \
    --resource-group "${RESOURCE_GROUP}" \
    --name "${CONTAINER_APP_NAME}" \
    --environment "${CONTAINER_ENV}" \
    --image "${IMAGE}" \
    --user-assigned "${IDENTITY_ID}" \
    --registry-server "${ACR_LOGIN_SERVER}" \
    --registry-identity "${IDENTITY_ID}" \
    --ingress external --target-port 8765 \
    "${RESOURCES[@]}" \
    --secrets "${SECRET_BINDINGS[@]}" \
    --env-vars "${ENV_VARS[@]}" \
    --revision-suffix "${SUFFIX}" \
    -o none
else
  echo "Updating ${CONTAINER_APP_NAME} ..."
  az_retry az containerapp identity assign -g "${RESOURCE_GROUP}" -n "${CONTAINER_APP_NAME}" --user-assigned "${IDENTITY_ID}" -o none
  az_retry az containerapp registry set -g "${RESOURCE_GROUP}" -n "${CONTAINER_APP_NAME}" \
    --server "${ACR_LOGIN_SERVER}" --identity "${IDENTITY_ID}" -o none
  sleep 10
  az_retry az containerapp secret set -g "${RESOURCE_GROUP}" -n "${CONTAINER_APP_NAME}" --secrets "${SECRET_BINDINGS[@]}" -o none
  az_retry az containerapp update -g "${RESOURCE_GROUP}" -n "${CONTAINER_APP_NAME}" \
    --image "${IMAGE}" "${RESOURCES[@]}" --set-env-vars "${ENV_VARS[@]}" --revision-suffix "${SUFFIX}" -o none
fi

FQDN="$(az containerapp show -g "${RESOURCE_GROUP}" -n "${CONTAINER_APP_NAME}" --query properties.configuration.ingress.fqdn -o tsv)"
echo "Waiting for https://${FQDN}/health ..."
for _ in $(seq 1 30); do
  if curl -fsS "https://${FQDN}/health" >/dev/null 2>&1; then
    echo "Healthy: https://${FQDN}/health"
    exit 0
  fi
  sleep 10
done
echo "::error::ignite-autopilot did not become healthy at https://${FQDN}/health"
exit 1
