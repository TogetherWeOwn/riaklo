#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
export WRANGLER_SEND_METRICS=false

(cd workers/api && worker-build --release . --locked)
python3 -B .github/scripts/wasm_budget.py check
npm run build

CLOUDFLARE_API_TOKEN="${CORE_API_CLOUDFLARE_API_TOKEN:-$CLOUDFLARE_API_TOKEN}" \
  python3 -B .github/scripts/deploy_core_api.py production
bash scripts/deploy-web.sh production
