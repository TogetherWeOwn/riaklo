#!/usr/bin/env bash
set -euo pipefail

target="${1:?missing deployment environment}"
: "${CLOUDFLARE_API_TOKEN:?missing Cloudflare deployment credential}"
: "${CLOUDFLARE_ACCOUNT_ID:?missing Cloudflare account ID}"
: "${WEB_URL:?missing deployment URL}"
[[ "${CF_WEB_ANALYTICS_TOKEN:-}" =~ ^[0-9a-fA-F]{32}$ ]] || {
  echo "Configure a Web Analytics site token for this environment." >&2
  exit 1
}

deploy_args=()
case "$target" in
  staging)
    [[ "$WEB_URL" =~ ^https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev$ ]]
    ;;
  production)
    [[ "$WEB_URL" =~ ^https://[a-z0-9-]+(\.[a-z0-9-]+)+$ && "$WEB_URL" != *.workers.dev ]]
    deploy_args=(--domain "${WEB_URL#https://}")
    node scripts/check-support-dns.mjs
    ;;
  test)
    lane="${2:?missing test-site lane}"
    bundle="${3:?missing test-site artifact directory}"
    [[ "$lane" =~ ^[a-z0-9]{1,32}$ ]]
    [[ "$WEB_URL" =~ ^https://[a-z0-9-]+\.([a-z0-9-]+)\.workers\.dev$ ]]
    workers_dev_subdomain="${BASH_REMATCH[1]}"
    prefix="$(python3 -c 'import tomllib; print(tomllib.load(open("wrangler.toml", "rb"))["env"]["test"]["name"])')"
    worker_name="$prefix-$lane-web"
    WEB_URL="https://$worker_name.$workers_dev_subdomain.workers.dev"
    [[ "${GIT_SHA:-}" =~ ^[0-9a-f]{40}$ ]]
    deploy_args=("$bundle/test-worker/index.js" --no-bundle --assets "$bundle/cloudflare" --name "$worker_name")
    ;;
  *) exit 2 ;;
esac

APP_NAME="$(python3 -c 'import tomllib; print(tomllib.load(open("workers/api/wrangler.toml", "rb"))["vars"]["APP_NAME"])')"
if [[ "$target" != test ]]; then
  GIT_SHA="$(git rev-parse HEAD)"
fi
export APP_NAME GIT_SHA
legal_preview=true
smoke_args=()
if [[ "$target" == production ]]; then
  npm run check:legal-production
  legal_preview=false
  deploy_args+=(--var "PRIVACY_EFFECTIVE_DATE:$PRIVACY_EFFECTIVE_DATE")
elif [[ "$target" == test && "${TEST_PRICING:-}" == true ]]; then
  BILLING_CATALOG="$(cat crates/core/tests/fixtures/billing-test-mode.json)"
  ACCOUNT_SIGNUP_URL="$(python3 -c 'import tomllib; print(tomllib.load(open("wrangler.toml", "rb"))["env"]["test"]["vars"]["ACCOUNT_SIGNUP_URL"])')"
  export BILLING_CATALOG ACCOUNT_SIGNUP_URL
  deploy_args+=(--var "PRICING_PAGE_ENABLED:true" --var "BILLING_CATALOG:$BILLING_CATALOG")
  smoke_args+=(--pricing)
fi
npm run worker:deploy -- --env "$target" "${deploy_args[@]}" \
  --var "APP_NAME:$APP_NAME" --var "GIT_SHA:$GIT_SHA" --var "CF_WEB_ANALYTICS_TOKEN:$CF_WEB_ANALYTICS_TOKEN" \
  --var "LEGAL_PREVIEW:$legal_preview"
python3 scripts/smoke-web.py "$WEB_URL" "${smoke_args[@]}"

if [[ "$target" == test ]]; then
  printf 'Test-site smoke passed for %s at %s\n' "$WEB_URL" "$GIT_SHA" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
  python3 .github/scripts/test_site_sweep.py --project "${prefix#ts-}" \
    --workers-only --only "$prefix-$lane" --delete-site --apply
fi
