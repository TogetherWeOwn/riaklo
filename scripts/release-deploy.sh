#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
export WRANGLER_SEND_METRICS=false
plan="${RUNNER_TEMP:?}/release-plan.json"

case "${1:?missing release phase}" in
  build)
    # Refuses a wrong workflow run, then reads production. Nothing is written in this phase.
    python3 -B .github/scripts/deploy_core_api.py --plan "$plan"
    (cd workers/api && worker-build --release . --locked)
    python3 -B .github/scripts/wasm_budget.py check
    npm run build
    ;;
  publish)
    python3 -B .github/scripts/deploy_core_api.py --publish "$plan"
    ;;
  *) exit 2 ;;
esac
