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

domain_args=()
case "$target" in
  staging)
    [[ "$WEB_URL" =~ ^https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev$ ]]
    ;;
  production)
    [[ "$WEB_URL" =~ ^https://[a-z0-9-]+(\.[a-z0-9-]+)+$ && "$WEB_URL" != *.workers.dev ]]
    domain_args=(--domain "${WEB_URL#https://}")
    ;;
  *) exit 2 ;;
esac

APP_NAME="$(python3 -c 'import tomllib; print(tomllib.load(open("workers/api/wrangler.toml", "rb"))["vars"]["APP_NAME"])')"
GIT_SHA="$(git rev-parse HEAD)"
export APP_NAME GIT_SHA
npm run worker:deploy -- --env "$target" "${domain_args[@]}" \
  --var "APP_NAME:$APP_NAME" --var "GIT_SHA:$GIT_SHA" --var "CF_WEB_ANALYTICS_TOKEN:$CF_WEB_ANALYTICS_TOKEN"
python3 scripts/smoke-web.py "$WEB_URL"
