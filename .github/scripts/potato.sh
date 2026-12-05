#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

export WRANGLER_SEND_METRICS=false

lint_scripts() {
  shellcheck .github/scripts/ci_changed_areas.sh .github/scripts/potato.sh \
    scripts/pre-push.sh scripts/bundle-test-site.sh
  node --check scripts/wait-for-worker.mjs
}

check_web() {
  npm run check
}

case "${1:---prereview}" in
  --prereview)
    base=$(git merge-base origin/main HEAD)
    declare -A areas
    while IFS='=' read -r area selected; do
      areas[$area]=$selected
    done < <(bash .github/scripts/ci_changed_areas.sh "$base" HEAD)
    lint_scripts
    if [[ ${areas[rust]} == true ]]; then cargo +stable fmt --all --check; fi
    if [[ ${areas[web]} == true ]]; then check_web; fi
    ;;
  --rust)
    crate=${2:?Supply a workspace package, for example suite-core}
    cargo +stable fmt --all --check
    cargo +stable clippy -p "$crate" --all-targets --locked -- -D warnings
    cargo +stable test -p "$crate" --locked
    ;;
  --worker)
    cargo +stable build -p suite-api-worker -p kofra-s3 --features kofra-s3/workers \
      --release --target wasm32-unknown-unknown --locked
    ;;
  --wasm-budget)
    # Needs `npm ci --ignore-scripts` in workers/api and worker-build 0.9.0.
    PYTHONPATH=.github/scripts python3 -B -m unittest discover -s .github/scripts/tests -p 'test_wasm_budget.py'
    (cd workers/api && worker-build --release . --locked)
    python3 -B .github/scripts/wasm_budget.py check
    ;;
  --web)
    lint_scripts
    check_web
    npm run build
    out=$(mktemp -d)
    trap 'rm -rf -- "$out"' EXIT
    node_modules/.bin/wrangler types "$out/worker-configuration.d.ts" \
      --env test --include-runtime=false --include-main-module=false
    bash scripts/bundle-test-site.sh
    ;;
  *)
    echo "Usage: $0 [--prereview | --rust PACKAGE | --worker | --wasm-budget | --web]" >&2
    exit 2
    ;;
esac
