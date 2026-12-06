#!/usr/bin/env bash
# Deploys one release of the Riaklo core. Called by .github/workflows/release.yml
# after setup-ci-deps installed Rust, worker-build, the root and workers/api npm
# dependencies.
#   staging     builds the API Worker and the web shell, exercises the API on its
#               isolated workers.dev test site (deploy_core_api.py test, which
#               deletes the site again), then deploys and smoke-tests the web
#               shell on staging (scripts/deploy-web.sh staging).
#   production  builds both, deploys the core API to production
#               (deploy_core_api.py production), then the web shell
#               (scripts/deploy-web.sh production). Both run the production flag
#               preflight (.github/scripts/release_preflight.py).
# Credentials come from the matching GitHub environment through the step env.
set -euo pipefail

target="${1:?usage: scripts/release-deploy.sh staging|production}"
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
export WRANGLER_SEND_METRICS=false

# The API Worker bundle (workers/api/build/index.js and index_bg.wasm) with the
# size-tuned release profile, as in CI's Worker sign-in job.
(cd workers/api && worker-build --release . --locked)
python3 -B .github/scripts/wasm_budget.py check
npm run build

core_api() {
  # The core API has its own Cloudflare token where one is set.
  CLOUDFLARE_API_TOKEN="${CORE_API_CLOUDFLARE_API_TOKEN:-$CLOUDFLARE_API_TOKEN}" \
    python3 -B .github/scripts/deploy_core_api.py "$1"
}

case "$target" in
  staging)
    core_api test
    bash scripts/deploy-web.sh staging
    ;;
  production)
    core_api production
    bash scripts/deploy-web.sh production
    ;;
  *)
    echo "unknown target: $target" >&2
    exit 2
    ;;
esac
