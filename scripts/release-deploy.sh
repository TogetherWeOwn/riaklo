#!/usr/bin/env bash
# Deploys main to production. Called by .github/workflows/deploy-production.yml
# after setup-ci-deps installed Rust, worker-build, the root and workers/api npm
# dependencies: builds the API Worker and the web shell, deploys the core API
# (deploy_core_api.py production), then the web shell (scripts/deploy-web.sh
# production). Both run the production flag preflight
# (.github/scripts/release_preflight.py). Credentials come from the production
# GitHub environment through the step env.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
export WRANGLER_SEND_METRICS=false

# The API Worker bundle (workers/api/build/index.js and index_bg.wasm) with the
# size-tuned release profile, as in CI's Worker sign-in job.
(cd workers/api && worker-build --release . --locked)
python3 -B .github/scripts/wasm_budget.py check
npm run build

# The core API has its own Cloudflare token where one is set.
CLOUDFLARE_API_TOKEN="${CORE_API_CLOUDFLARE_API_TOKEN:-$CLOUDFLARE_API_TOKEN}" \
  python3 -B .github/scripts/deploy_core_api.py production
bash scripts/deploy-web.sh production
