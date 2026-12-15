#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
export WRANGLER_SEND_METRICS=false

# Reads only. A missing prerequisite stops the release before anything is built or changed.
python3 -B .github/scripts/deploy_core_api.py --preflight

(cd workers/api && worker-build --release . --locked)
python3 -B .github/scripts/wasm_budget.py check
npm run build

# The API Worker binds the web Worker, and Cloudflare refuses a binding to a Worker that does not exist.
bash scripts/deploy-web.sh production
CLOUDFLARE_API_TOKEN="${CORE_API_CLOUDFLARE_API_TOKEN:-$CLOUDFLARE_API_TOKEN}" \
  python3 -B .github/scripts/deploy_core_api.py
