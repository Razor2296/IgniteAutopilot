#!/usr/bin/env bash
# Sourced by deploy-autopilot-cloudrun.sh under set -euo pipefail.
service_args=("$CLOUD_RUN_SERVICE" --project "$GCP_PROJECT_ID" --region "$GCP_REGION" --quiet)

capture_scaling() {
  local state mode count
  disabled=false
  if ! state=$(gcloud run services describe "${service_args[@]}" \
    --format="value(metadata.annotations.'run.googleapis.com/scalingMode',metadata.annotations.'run.googleapis.com/manualInstanceCount')" 2>&1); then
    case "$state" in
      *"Could not find service"*|*NOT_FOUND*) return 0 ;;
      *) echo "$state" >&2; return 1 ;;
    esac
  fi
  state=${state//$'\r'/}
  read -r mode count <<< "${state##*$'\n'}"
  # Cloud Run may omit the zero count on a disabled service.
  if [[ $mode == manual && ${count:-0} == 0 ]]; then
    disabled=true
  fi
}

restore_scaling() {
  local result=$? attempt
  trap - EXIT
  trap '' INT TERM
  for attempt in 1 2 3; do
    if gcloud run services update "${service_args[@]}" --scaling=0; then
      exit "$result"
    fi
    sleep 3
  done
  echo "::error::Failed to restore $CLOUD_RUN_SERVICE to zero instances" >&2
  exit 1
}

check_health() {
  local url
  url=$(gcloud run services describe "${service_args[@]}" --format='value(status.url)' | tr -d '\r')
  [[ $url == https://?* ]] || { echo "::error::Missing Cloud Run URL"; return 1; }
  (
    if [[ $disabled == true ]]; then
      trap restore_scaling EXIT
      trap 'exit 130' INT
      trap 'exit 143' TERM
      gcloud run services update "${service_args[@]}" --scaling=1
    fi
    for ((attempt=1; attempt<=20; attempt++)); do
      if code=$(curl -sS --connect-timeout 5 --max-time 15 -o /dev/null -w '%{http_code}' "$url/health") && [[ $code == 200 ]]; then
        exit 0
      fi
      sleep 6
    done
    echo "::error::$url/health did not return HTTP 200" >&2
    exit 1
  )
  echo "Healthy: $url/health"
  echo "url=$url" >> "${GITHUB_OUTPUT:-/dev/null}"
}
