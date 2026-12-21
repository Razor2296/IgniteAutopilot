#!/usr/bin/env bash
# Deploy the ignite-autopilot image (already pushed to Artifact Registry) to Google Cloud Run.
# Secrets come from Secret Manager (autopilot-* names, copied from Key Vault by scripts/Setup-CloudDeploy.ps1);
# the required engine token must exist, the rest are bound only when present.
set -euo pipefail

: "${GCP_PROJECT_ID:?}"
: "${GCP_REGION:?}"
: "${CLOUD_RUN_SERVICE:?}"
: "${IMAGE:?}"

# "ENV_NAME:secret-name"
REQUIRED=("AUTOPILOT_ENGINE_TOKEN:autopilot-engine-token")
OPTIONAL=(
  "ANTHROPIC_API_KEY:autopilot-anthropic-api-key"
  "GEMINI_API_KEY:autopilot-gemini-api-key"
  "AZURE_OPENAI_API_KEY:autopilot-azure-openai-api-key"
  "AZURE_OPENAI_ENDPOINT:autopilot-azure-openai-endpoint"
  "GROK_API_KEY:autopilot-grok-api-key"
  "PERPLEXITY_API_KEY:autopilot-perplexity-api-key"
  "DEEPSEEK_API_KEY:autopilot-deepseek-api-key"
  "AUTOPILOT_DATABASE_URL:autopilot-database-url"
  "IGNITE_API_KEY:autopilot-ignite-api-key"
  "AUTOPILOT_APIM_IGNITE_KEY:autopilot-apim-ignite-key"
  "AUTOPILOT_SMTP_PASSWORD:autopilot-smtp-password"
)

SECRETS=()
for pair in "${REQUIRED[@]}"; do
  if ! gcloud secrets describe "${pair##*:}" --project "${GCP_PROJECT_ID}" >/dev/null 2>&1; then
    echo "::error::Secret Manager ${pair##*:} is missing (run scripts/Setup-CloudDeploy.ps1 once)."
    exit 1
  fi
  SECRETS+=("${pair%%:*}=${pair##*:}:latest")
done
for pair in "${OPTIONAL[@]}"; do
  if gcloud secrets describe "${pair##*:}" --project "${GCP_PROJECT_ID}" >/dev/null 2>&1; then
    SECRETS+=("${pair%%:*}=${pair##*:}:latest")
  else
    echo "NOTE: Secret Manager ${pair##*:} not found — ${pair%%:*} stays unset."
  fi
done
SECRET_ARG="$(IFS=,; echo "${SECRETS[*]}")"

ENV_VARS="AUTOPILOT_HOST=0.0.0.0,AUTOPILOT_DATA_DIR=/data,AUTOPILOT_MCP_REGISTRY=mcp_servers.cloud.json,AUTOPILOT_DISABLE_VAULT=1,AUTOPILOT_IGNITE_WATCH_ENABLED=false,AUTOPILOT_NOTIFY_WATCHERS=false,AUTOPILOT_RUNTIME_MODE=local,AUTOPILOT_EXPOSE_MCP_SERVERS=documents;agent,AUTOPILOT_MCP_WATCHES_ENABLED=false"

echo "Deploying ${IMAGE} to Cloud Run ${CLOUD_RUN_SERVICE} (${GCP_REGION}) ..."
gcloud run deploy "${CLOUD_RUN_SERVICE}" \
  --project "${GCP_PROJECT_ID}" \
  --region "${GCP_REGION}" \
  --image "${IMAGE}" \
  --platform managed \
  --allow-unauthenticated \
  --port 8765 \
  --cpu 1 --memory 2Gi \
  --min-instances 0 --max-instances 1 \
  --set-env-vars "${ENV_VARS}" \
  --set-secrets "${SECRET_ARG}" \
  --quiet

URL="$(gcloud run services describe "${CLOUD_RUN_SERVICE}" --project "${GCP_PROJECT_ID}" --region "${GCP_REGION}" --format='value(status.url)')"
for _ in $(seq 1 20); do
  if curl -fsS "${URL}/health" >/dev/null 2>&1; then
    echo "Healthy: ${URL}/health"
    echo "url=${URL}" >> "${GITHUB_OUTPUT:-/dev/null}"
    exit 0
  fi
  sleep 6
done
echo "::error::${CLOUD_RUN_SERVICE} did not become healthy at ${URL}/health"
exit 1
