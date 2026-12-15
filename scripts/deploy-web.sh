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
step=
case "$target" in
  production)
    [[ "$WEB_URL" =~ ^https://[a-z0-9-]+(\.[a-z0-9-]+)+$ && "$WEB_URL" != *.workers.dev ]]
    python3 -B .github/scripts/release_preflight.py
    # Production passes Wrangler no hostname. In CI it replaces whatever holds one, so the
    # release attaches hostnames itself, between the upload and the smoke.
    step="${2:?missing web release step}"
    [[ "$step" == prepare || "$step" == smoke ]]
    [[ "$step" == smoke ]] || prepared="${3:?missing file for the prepared upload}"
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

pricing_setting() {
  python3 -c 'import sys, tomllib; print(tomllib.load(open("wrangler.toml", "rb"))["env"][sys.argv[1]]["vars"].get(sys.argv[2], ""))' "$target" "$1"
}

legal_preview=true
smoke_args=()
if [[ "$target" == production ]]; then
  legal_preview=false
  # A failing assignment stops the script under set -e, unlike a command inside [[ ]].
  legal_mode="$(python3 -B .github/scripts/release_preflight.py legal-mode)"
  if [[ "$legal_mode" == draft ]]; then
    echo "Draft legal documents: public sign-up is closed."
    export LEGAL_DRAFT=true
    deploy_args+=(--var "LEGAL_DRAFT:true")
  else
    [[ "$legal_mode" == final ]]
    npm run check:legal-production
    deploy_args+=(--var "PRIVACY_EFFECTIVE_DATE:$PRIVACY_EFFECTIVE_DATE" --var "LEGAL_DRAFT:false")
  fi
  pricing_page="$(pricing_setting PRICING_PAGE_ENABLED)"
  paid_billing="$(pricing_setting PAID_BILLING_ENABLED)"
  if [[ "$pricing_page" == true ]]; then
    ACCOUNT_SIGNUP_URL="$(pricing_setting ACCOUNT_SIGNUP_URL)"
    smoke_args+=(--free-pricing)
    if [[ "$paid_billing" == true ]]; then
      BILLING_CATALOG="$(pricing_setting BILLING_CATALOG)"
      export BILLING_CATALOG
      smoke_args=(--pricing)
    fi
    export ACCOUNT_SIGNUP_URL
  fi
elif [[ "$target" == test && ( "${TEST_PRICING:-}" == true || "${TEST_FREE_PRICING:-}" == true ) ]]; then
  if [[ "${TEST_PRICING:-}" == true && "${TEST_FREE_PRICING:-}" == true ]]; then
    echo "Select only one test site pricing mode." >&2
    exit 2
  fi
  BILLING_CATALOG="$(cat crates/core/tests/fixtures/billing-test-mode.json)"
  ACCOUNT_SIGNUP_URL="$(pricing_setting ACCOUNT_SIGNUP_URL)"
  export BILLING_CATALOG ACCOUNT_SIGNUP_URL
  deploy_args+=(--var "PRICING_PAGE_ENABLED:true" --var "BILLING_CATALOG:$BILLING_CATALOG")
  if [[ "${TEST_PRICING:-}" == true ]]; then
    deploy_args+=(--var "PAID_BILLING_ENABLED:true")
    smoke_args+=(--pricing)
  else
    smoke_args+=(--free-pricing)
  fi
fi
upload=(npm run worker:deploy -- --env "$target" "${deploy_args[@]}"
  --var "APP_NAME:$APP_NAME" --var "GIT_SHA:$GIT_SHA" --var "CF_WEB_ANALYTICS_TOKEN:$CF_WEB_ANALYTICS_TOKEN"
  --var "LEGAL_PREVIEW:$legal_preview")
if [[ "$step" == prepare ]]; then
  # Every check above is done. The release reads production again, then runs this command itself.
  printf '%s\0' "${upload[@]}" > "$prepared"
  exit 0
fi
if [[ "$step" != smoke ]]; then
  "${upload[@]}"
fi
python3 scripts/smoke-web.py "$WEB_URL" "${smoke_args[@]}"

if [[ "$target" == test ]]; then
  printf 'Test-site smoke passed for %s at %s\n' "$WEB_URL" "$GIT_SHA" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
  if [[ "${KEEP_SITE:-}" == true ]]; then
    printf 'web_url=%s\n' "$WEB_URL" >> "${GITHUB_OUTPUT:-/dev/null}"
  else
    python3 .github/scripts/test_site_sweep.py --project "${prefix#ts-}" \
      --workers-only --only "$prefix-$lane" --delete-site --apply
  fi
fi
