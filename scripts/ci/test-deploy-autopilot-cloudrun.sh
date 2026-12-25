#!/usr/bin/env bash
set -euo pipefail
export GCP_PROJECT_ID=test GCP_REGION=test CLOUD_RUN_SERVICE=test IMAGE=test
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export GITHUB_OUTPUT="$work/output" log="$work/log"
gcloud() {
  case "$*" in
    *status.url*) echo https://test ;;
    *scalingMode*)
      case "$scenario" in
        auto) echo auto ;;
        active) printf 'manual\t2\n' ;;
        omitted) echo manual ;;
        new) echo NOT_FOUND >&2; return 1 ;;
        denied) echo PERMISSION_DENIED >&2; return 1 ;;
        *) printf 'manual\t0\n' ;;
      esac ;;
    "run deploy"*) printf D >> "$log"; [[ $scenario != deploy ]] ;;
    *--scaling=1*) printf U >> "$log"; [[ $scenario != startup ]] ;;
    *--scaling=0*) printf Z >> "$log"; [[ $scenario != cleanup ]] ;;
    "secrets describe"*) return 0 ;;
    *) return 1 ;;
  esac
}
curl() {
  printf H >> "$log"
  if [[ $scenario == redirect ]]; then echo 302
  elif [[ $scenario == retry && $(<"$log") == DUH ]]; then echo 503
  else echo 200; fi
}
sleep() { :; }
export -f gcloud curl sleep
run_case() {
  export scenario=$1
  local status=0
  : > "$log"
  : > "$GITHUB_OUTPUT"
  bash "$(dirname "$0")/deploy-autopilot-cloudrun.sh" > "$work/result" 2>&1 || status=$?
  if [[ $status != "$2" || $(<"$log") != "$3" || ( $status == 0 && $(<"$GITHUB_OUTPUT") != url=https://test ) || ( $status != 0 && -s $GITHUB_OUTPUT ) ]]; then
    cat "$work/result"
    echo "Failed $1 with status $status and calls $(<"$log")"
    exit 1
  fi
  echo "Passed $1"
}
run_case auto 0 DH
run_case active 0 DH
run_case new 0 DH
run_case omitted 0 DUHZ
run_case retry 0 DUHHZ
run_case denied 1 ''
run_case startup 1 DUZ
run_case deploy 1 D
run_case redirect 1 DUHHHHHHHHHHHHHHHHHHHHZ
run_case cleanup 1 DUHZZZ
